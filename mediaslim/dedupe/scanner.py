from __future__ import annotations

import logging
import sqlite3
import threading
import time
from array import array
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from tempfile import SpooledTemporaryFile
from typing import TypeVar

import cv2
from PIL import Image

from .candidates import candidate_rows
from .config import Settings
from mediaslim.db.database import Database
from .exact import find_exact_copies
from .filesystem import FileChangedError, FileInfo, require_unchanged
from .imaging import (
    CompareMetrics,
    Fingerprint,
    ImageArrayCache,
    discover_images,
    fingerprint,
    strict_compare,
)


@dataclass(slots=True)
class ScanResult:
    images: int
    candidate_pairs: int
    verified_pairs: int
    duplicate_groups: int
    errors: list[str]
    cancelled: bool = False


@dataclass(slots=True)
class ScanProgress:
    percent: int
    stage_index: int
    stage_key: str
    stage_name: str
    current: int
    total: int
    message: str
    stage_done: bool = False


SCAN_STAGES: tuple[tuple[str, str], ...] = (
    ("discover", "索引图像"),
    ("fingerprint", "计算指纹"),
    ("persist", "保存索引"),
    ("candidate", "候选检索"),
    ("verify", "严格验证"),
    ("group", "安全分组"),
)


_T = TypeVar("_T")
_R = TypeVar("_R")


def _bounded_as_completed(
    executor: ThreadPoolExecutor,
    items: Iterable[_T],
    fn: Callable[[_T], _R],
    max_pending: int,
    stop_event: threading.Event,
    *,
    drain_on_stop: bool = False,
) -> Iterator[tuple[_T, Future[_R]]]:
    """Yield completed futures without enqueueing the entire workload."""
    iterator = iter(items)
    pending: dict[Future[_R], _T] = {}
    limit = max(1, int(max_pending))

    def cancel_pending() -> None:
        for future in tuple(pending):
            if future.cancel():
                pending.pop(future)

    def fill() -> None:
        while len(pending) < limit and not stop_event.is_set():
            try:
                item = next(iterator)
            except StopIteration:
                return
            pending[executor.submit(fn, item)] = item

    fill()
    while pending:
        if stop_event.is_set():
            cancel_pending()
            if not drain_on_stop or not pending:
                return

        done, _ = wait(
            pending,
            timeout=0.10,
            return_when=FIRST_COMPLETED,
        )
        if stop_event.is_set() and not drain_on_stop:
            cancel_pending()
            return

        for future in done:
            item = pending.pop(future)
            if not future.cancelled():
                yield item, future

        fill()


def build_safe_groups(
    adjacency: dict[int, set[int]],
    file_sizes: list[int],
    stop_event: threading.Event | None = None,
) -> list[list[int]]:
    """
    Conservative grouping:
    each added member must have a verified SAME edge to every member already
    in the group. This prevents unsafe transitive chains such as A~B, B~C,
    but A!=C from becoming one deletion group.
    """
    remaining = set(adjacency)
    groups: list[list[int]] = []

    order = sorted(
        remaining,
        key=lambda i: file_sizes[i],
        reverse=True,
    )

    for anchor in order:
        if stop_event is not None and stop_event.is_set():
            return groups
        if anchor not in remaining:
            continue

        clique = [anchor]
        candidates = sorted(
            adjacency[anchor] & remaining,
            key=lambda i: file_sizes[i],
            reverse=True,
        )

        for candidate in candidates:
            if stop_event is not None and stop_event.is_set():
                return groups
            if candidate not in remaining:
                continue
            if all(candidate in adjacency[member] for member in clique):
                clique.append(candidate)

        if len(clique) >= 2:
            groups.append(clique)
            remaining.difference_update(clique)
        else:
            remaining.remove(anchor)

    return groups


_CACHE_WRITE_BATCH = 64
_PAIR_MEMORY_BYTES = 8 * 1024 * 1024
_PAIR_READ_BYTES = array("I").itemsize * 2 * 4096
_IMAGE_ERRORS = (
    OSError,
    ValueError,
    SyntaxError,
    cv2.error,
    Image.DecompressionBombError,
)
_SCAN_INPUT_ERRORS = (FileChangedError, FileNotFoundError, PermissionError)


def _read_pairs(stream: SpooledTemporaryFile[bytes]) -> Iterator[tuple[int, int]]:
    stream.seek(0)
    while data := stream.read(_PAIR_READ_BYTES):
        packed = array("I")
        packed.frombytes(data)
        yield from zip(packed[::2], packed[1::2], strict=True)


class Scanner:
    """Build one scan from stable fingerprints and publish it only on success."""

    def __init__(
        self,
        db: Database,
        settings: Settings,
        logger: logging.Logger,
    ) -> None:
        # Image-level parallelism is managed by our bounded worker pools.
        cv2.setNumThreads(1)
        self.db = db
        self.settings = settings
        self.logger = logger
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def reset_stop(self) -> None:
        """Prepare the scanner for a new run before its worker thread starts."""
        self._stop.clear()

    def _fingerprint_files(
        self,
        files: list[FileInfo],
        workers: int,
        errors: list[str],
        report: Callable[[int], None],
    ) -> list[list[Fingerprint]]:
        cached = self.db.load_fingerprints(files)
        cached_hashes = {
            path: fp.file_hash for path, fp in cached.items() if fp.file_hash
        }
        by_size: dict[int, list[FileInfo]] = defaultdict(list)
        for item in files:
            by_size[item.file_size].append(item)

        hashes: dict[str, str] = {}
        copy_classes: dict[str, list[FileInfo]] = {}
        aliases: set[str] = set()
        representatives: dict[str, list[Fingerprint]] = {}
        work: list[FileInfo] = []
        to_save: list[Fingerprint] = []
        completed = 0

        def store(fp: Fingerprint) -> None:
            members = copy_classes.get(fp.path, [fp.file_info])
            expanded = []
            for item in members:
                previous = cached.get(item.path)
                digest = hashes.get(item.path, previous.file_hash if previous else None)
                member = replace(
                    fp,
                    path=item.path,
                    file_size=item.file_size,
                    mtime_ns=item.mtime_ns,
                    file_hash=digest,
                )
                expanded.append(member)
                if previous is None or previous.file_hash != digest:
                    to_save.append(member)
            representatives[fp.path] = expanded
            if len(to_save) >= _CACHE_WRITE_BATCH:
                self.db.save_fingerprints(to_save)
                to_save.clear()

        def exact_bucket(
            bucket: list[FileInfo],
        ) -> tuple[list[list[FileInfo]], dict[str, str]]:
            return find_exact_copies(bucket, cached_hashes, self._stop, self.logger)

        buckets = (bucket for bucket in by_size.values() if len(bucket) > 1)
        with ThreadPoolExecutor(max_workers=workers) as executor:
            for _, future in _bounded_as_completed(
                executor,
                buckets,
                exact_bucket,
                workers * 2,
                self._stop,
            ):
                classes, digests = future.result()
                hashes.update(digests)
                for members in classes:
                    leader = next(
                        (item for item in members if item.path in cached), members[0]
                    )
                    copies = [item for item in members if item != leader]
                    copy_classes[leader.path] = [leader, *copies]
                    aliases.update(item.path for item in copies)

            for item in files:
                if self._stop.is_set():
                    break
                if item.path in aliases:
                    continue
                fp = cached.get(item.path)
                if fp is None:
                    work.append(item)
                else:
                    store(fp)
                    completed += len(representatives[item.path])
            report(completed)

            for item, future in _bounded_as_completed(
                executor,
                work,
                fingerprint,
                workers * 2,
                self._stop,
                drain_on_stop=True,
            ):
                try:
                    fp = future.result()
                except _SCAN_INPUT_ERRORS:
                    if not self._stop.is_set():
                        raise
                except _IMAGE_ERRORS as exc:
                    message = f"读取失败: {item.path} | {exc}"
                    errors.append(message)
                    self.logger.warning("%s", message)
                else:
                    store(fp)
                completed += (
                    len(copy_classes[item.path]) if item.path in copy_classes else 1
                )
                report(completed)

        if to_save:
            self.db.save_fingerprints(to_save)
        return [
            representatives[item.path] for item in files if item.path in representatives
        ]

    def run(
        self,
        folders: list[str],
        progress: Callable[[ScanProgress], None] | None = None,
    ) -> ScanResult:
        """Scan the requested roots and preserve the prior review on cancellation."""
        settings = replace(self.settings)
        errors: list[str] = []
        last_emit_at = 0.0
        last_emit_stage = -1

        def emit(
            percent: int,
            stage_index: int,
            current: int,
            total: int,
            message: str,
            *,
            stage_done: bool = False,
        ) -> None:
            nonlocal last_emit_at, last_emit_stage

            if not progress or self._stop.is_set():
                return

            now = time.monotonic()
            force = (
                stage_done
                or stage_index != last_emit_stage
                or current <= 0
                or (total > 0 and current >= total)
            )
            if not force and now - last_emit_at < 0.06:
                return

            last_emit_at = now
            last_emit_stage = stage_index
            stage_key, stage_name = SCAN_STAGES[stage_index]
            progress(
                ScanProgress(
                    percent=max(0, min(100, percent)),
                    stage_index=stage_index,
                    stage_key=stage_key,
                    stage_name=stage_name,
                    current=max(0, current),
                    total=max(0, total),
                    message=message,
                    stage_done=stage_done,
                )
            )

        def cancelled_result(
            images: int = 0,
            candidate_pairs: int = 0,
            verified_pairs: int = 0,
        ) -> ScanResult:
            self.logger.info(
                "Scan cancelled: images=%d candidates=%d verified=%d errors=%d",
                images,
                candidate_pairs,
                verified_pairs,
                len(errors),
            )
            return ScanResult(
                images=images,
                candidate_pairs=candidate_pairs,
                verified_pairs=verified_pairs,
                duplicate_groups=0,
                errors=errors,
                cancelled=True,
            )

        if self._stop.is_set():
            return cancelled_result()
        if not folders:
            return ScanResult(0, 0, 0, 0, [])

        emit(0, 0, 0, len(folders), "正在遍历所选目录并索引受支持的图像…")
        files = discover_images(folders, settings.include_subfolders, self._stop)
        if self._stop.is_set():
            return cancelled_result()
        emit(
            4,
            0,
            len(folders),
            len(folders),
            f"索引完成，共发现 {len(files)} 张图像",
            stage_done=True,
        )
        self.logger.info(
            "Scan started: %d images from %d folders", len(files), len(folders)
        )

        emit(4, 1, 0, len(files), "正在复用缓存、核对字节副本并计算图像指纹…")

        def report_fingerprints(current: int) -> None:
            emit(
                4 + int(30 * current / max(1, len(files))),
                1,
                current,
                len(files),
                f"处理图像指纹 {current}/{len(files)}",
            )

        classes = self._fingerprint_files(
            files,
            max(1, min(int(settings.fingerprint_workers), len(files))),
            errors,
            report_fingerprints,
        )
        image_count = sum(map(len, classes))
        if self._stop.is_set():
            return cancelled_result(images=image_count)
        emit(
            34,
            1,
            len(files),
            len(files),
            f"指纹计算完成，可用图像 {image_count} 张",
            stage_done=True,
        )
        emit(40, 2, image_count, image_count, "增量图像索引已保存", stage_done=True)

        classes.sort(key=lambda group: group[0].width / group[0].height)
        valid = [group[0] for group in classes]
        with SpooledTemporaryFile(
            max_size=_PAIR_MEMORY_BYTES, mode="w+b"
        ) as candidates:
            candidate_count = 0
            emit(40, 3, 0, len(valid), "正在按宽高比、pHash、颜色和缩略图筛选候选对…")
            for i, neighbors in candidate_rows(valid, settings, self._stop):
                if neighbors.size:
                    # Pack pairs in ascending (left, right) order for reuse of the
                    # same decoded input across adjacent verification tasks.
                    packed = array("I", (i, 0)) * len(neighbors)
                    packed[1::2] = array("I", neighbors.tolist())
                    candidates.write(packed.tobytes())
                    candidate_count += len(neighbors)
                elif i % 25 == 0 or i == len(valid) - 1:
                    emit(
                        40 + int(15 * (i + 1) / len(valid)),
                        3,
                        i + 1,
                        len(valid),
                        f"候选检索 {i + 1}/{len(valid)} · 已发现 {candidate_count} 对",
                    )
            if self._stop.is_set():
                return cancelled_result(image_count, candidate_count)
            emit(
                55,
                3,
                len(valid),
                len(valid),
                f"候选检索完成，共 {candidate_count} 对",
                stage_done=True,
            )

            adjacency: dict[int, set[int]] = {}
            verified = 0
            emit(55, 4, 0, candidate_count, f"准备严格验证 {candidate_count} 个候选对…")
            compare_workers = max(
                1, min(int(settings.compare_workers), candidate_count)
            )
            cache_bytes = min(192, max(32, compare_workers * 16)) * 1024 * 1024
            image_cache = ImageArrayCache(
                cache_bytes,
                settings.verify_max_side,
                {fp.path: fp.file_info for fp in valid},
            )

            def compare_pair(pair: tuple[int, int]) -> CompareMetrics:
                i, j = pair
                return strict_compare(
                    valid[i].path,
                    valid[j].path,
                    settings,
                    image_cache,
                    early_exit=True,
                )

            try:
                if candidate_count:
                    with ThreadPoolExecutor(max_workers=compare_workers) as executor:
                        for pair, future in _bounded_as_completed(
                            executor,
                            _read_pairs(candidates),
                            compare_pair,
                            compare_workers * 2,
                            self._stop,
                        ):
                            i, j = pair
                            try:
                                metrics = future.result()
                            except _SCAN_INPUT_ERRORS:
                                raise
                            except _IMAGE_ERRORS as exc:
                                message = f"对比失败: {valid[i].path} <-> {valid[j].path} | {exc}"
                                errors.append(message)
                                self.logger.warning("%s", message)
                            else:
                                if metrics.same:
                                    adjacency.setdefault(i, set()).add(j)
                                    adjacency.setdefault(j, set()).add(i)
                                    self.logger.debug(
                                        "MATCH | %s | %s | ssim=%.6f mae=%.3f edge=%.4f local=%.4f",
                                        valid[i].path,
                                        valid[j].path,
                                        metrics.ssim,
                                        metrics.mae,
                                        metrics.edge_mismatch,
                                        metrics.local_change_frac,
                                    )
                            verified += 1
                            emit(
                                55 + int(41 * verified / candidate_count),
                                4,
                                verified,
                                candidate_count,
                                f"严格验证 {verified}/{candidate_count}",
                            )
            finally:
                image_cache.clear()
            if self._stop.is_set():
                return cancelled_result(image_count, candidate_count, verified)
            emit(
                96,
                4,
                verified,
                candidate_count,
                f"严格验证完成，共处理 {verified} 对",
                stage_done=True,
            )

        emit(96, 5, 0, 0, "正在构建安全分组并核对文件状态…")
        groups = build_safe_groups(
            adjacency, [fp.file_size for fp in valid], self._stop
        )
        grouped = {i for group in groups for i in group}
        groups.extend(
            [i]
            for i, copies in enumerate(classes)
            if len(copies) > 1 and i not in grouped
        )
        if self._stop.is_set():
            return cancelled_result(image_count, candidate_count, verified)

        publish = []
        for index, group in enumerate(groups, 1):
            members = [fp for i in group for fp in classes[i]]
            for fp in members:
                if self._stop.is_set():
                    return cancelled_result(image_count, candidate_count, verified)
                require_unchanged(fp.file_info)
            publish.append(members)
            emit(
                96 + int(3 * index / len(groups)),
                5,
                index,
                len(groups),
                f"核对分组 {index}/{len(groups)}",
            )
        if not self.db.replace_groups(publish, self._stop):
            return cancelled_result(image_count, candidate_count, verified)

        # Review data is already committed. A maintenance failure does not
        # change the success of the scan.
        try:
            self.db.prune_missing(
                folders,
                settings.include_subfolders,
                {item.path for item in files},
                self.logger,
                self._stop,
            )
        except sqlite3.Error as exc:
            self.logger.warning("Orphan cache cleanup failed: %s", exc)

        emit(
            100,
            5,
            len(groups),
            len(groups),
            f"完成：{len(groups)} 组待审核",
            stage_done=True,
        )
        self.logger.info(
            "Scan finished: images=%d candidates=%d verified=%d groups=%d errors=%d",
            image_count,
            candidate_count,
            verified,
            len(groups),
            len(errors),
        )
        return ScanResult(image_count, candidate_count, verified, len(groups), errors)
