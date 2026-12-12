"""Multi-stage duplicate video scanner with SQLite caching, HDD protection, and safe grouping."""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import numpy as np

from mediaslim.db.database import Database
from mediaslim.dedupe.exact import find_exact_copies
from mediaslim.dedupe.filesystem import FileChangedError, FileInfo, require_unchanged
from mediaslim.dedupe.scanner import (
    ScanProgress,
    ScanResult,
    _bounded_as_completed,
    build_safe_groups,
)
from mediaslim.dedupe.storage_io import (
    DriveDisconnectedError,
    DriveGuard,
    SequentialPrefetcher,
    drive_root_key,
    is_drive_online,
    resolve_sequential_drives,
)
from mediaslim.dedupe.video_config import VideoDedupeSettings
from mediaslim.dedupe.video_fingerprint import (
    SAMPLE_COUNT,
    VideoFingerprint,
    compare_video_fingerprints,
    discover_videos,
    fingerprint_video,
    video_quality_key,
)

VIDEO_SCAN_STAGES: tuple[tuple[str, str], ...] = (
    ("discover", "索引视频"),
    ("fingerprint", "抽帧指纹"),
    ("persist", "保存索引"),
    ("candidate", "候选检索"),
    ("verify", "帧序列验证"),
    ("group", "安全分组"),
)

_CACHE_WRITE_BATCH = 24
_WINDOW_BLOCK = 512
_PARALLEL_VERIFY_MIN_PAIRS = 2000
_MAX_DISCONNECT_RETRIES = 3
_VIDEO_ERRORS = (OSError, ValueError, RuntimeError)
_SCAN_INPUT_ERRORS = (FileChangedError, FileNotFoundError, PermissionError)
_POPCOUNT_LUT = np.array([value.bit_count() for value in range(256)], dtype=np.uint8)
_BITWISE_COUNT = getattr(np, "bitwise_count", None)


def _popcount_u64(values: np.ndarray) -> np.ndarray:
    if _BITWISE_COUNT is not None:
        return _BITWISE_COUNT(values)
    return _POPCOUNT_LUT[values.view(np.uint8).reshape(*values.shape, 8)].sum(axis=-1)


def _find_video_candidates(
    valid: list[VideoFingerprint],
    settings: VideoDedupeSettings,
    stop_event: threading.Event,
    on_progress: Callable[[int, int], None] | None = None,
) -> list[tuple[int, int]]:
    """Screen duration-sorted videos using vectorized aspect ratio and pHash bounds."""
    n = len(valid)
    if n < 2 or stop_event.is_set():
        return []

    durations = np.array([fp.duration for fp in valid], dtype=np.float64)
    ratios = np.array(
        [fp.width / max(1, fp.height) for fp in valid], dtype=np.float64
    )
    hashes = np.array(
        [[h & 0xFFFFFFFFFFFFFFFF for h in fp.frame_hashes] for fp in valid],
        dtype=np.uint64,
    )
    valid_mask = np.array(
        [[b >= 1 for b in fp.frame_valid] for fp in valid], dtype=bool
    )

    dur_tol_s = settings.duration_tol_seconds
    dur_tol_r = settings.duration_tol_ratio
    ar_tol = settings.aspect_ratio_rel_tol
    max_dist = settings.frame_phash_max_dist
    min_matched = settings.min_matched_frames

    candidates: list[tuple[int, int]] = []
    right = 0
    for left in range(n):
        if stop_event.is_set():
            return candidates
        d_l = durations[left]
        if right <= left:
            right = left + 1
        while right < n and durations[right] - d_l <= max(dur_tol_s, d_l * dur_tol_r):
            right += 1

        if right > left + 1:
            ar_l = ratios[left]
            h_l = hashes[left]
            vok_l = valid_mask[left]
            for start in range(left + 1, right, _WINDOW_BLOCK):
                if stop_event.is_set():
                    return candidates
                end = min(right, start + _WINDOW_BLOCK)
                ar_r = ratios[start:end]
                ar_ok = np.abs(ar_l - ar_r) <= ar_tol * np.maximum(ar_l, ar_r)
                if not np.any(ar_ok):
                    continue
                idx_sub = np.flatnonzero(ar_ok) + start
                h_r = hashes[idx_sub]
                vok_r = valid_mask[idx_sub]
                keep = np.zeros(len(idx_sub), dtype=bool)
                for delta in (0, -1, 1):
                    if delta == 0:
                        la, lb = slice(None), slice(None)
                    elif delta == -1:
                        la, lb = slice(1, SAMPLE_COUNT), slice(0, SAMPLE_COUNT - 1)
                    else:
                        la, lb = slice(0, SAMPLE_COUNT - 1), slice(1, SAMPLE_COUNT)
                    comp = vok_l[la] & vok_r[:, lb]
                    comp_cnt = comp.sum(axis=1)
                    dists = _popcount_u64(h_l[la] ^ h_r[:, lb])
                    hits = (comp & (dists <= max_dist)).sum(axis=1)
                    req = np.minimum(min_matched, comp_cnt)
                    keep |= (comp_cnt >= 2) & (hits >= req)
                if np.any(keep):
                    for j in idx_sub[keep]:
                        candidates.append((left, int(j)))

        if on_progress is not None and (left % 100 == 0 or left == n - 1):
            on_progress(left + 1, len(candidates))
    return candidates


class VideoScanner:
    """Scan directories for multi-resolution/duplicate videos and publish safe groups."""

    def __init__(
        self,
        db: Database,
        settings: VideoDedupeSettings,
        logger: logging.Logger,
    ) -> None:
        self.db = db
        self.settings = settings
        self.logger = logger
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def reset_stop(self) -> None:
        self._stop.clear()

    def _fingerprint_videos(
        self,
        files: list[FileInfo],
        workers: int,
        settings: VideoDedupeSettings,
        sequential_drives: set[str],
        drive_guard: DriveGuard,
        errors: list[str],
        report: Callable[[int, str | None], None],
    ) -> list[list[VideoFingerprint]]:
        cached = self.db.load_video_fingerprints(files, include_preview=False)
        cached_hashes = {
            path: fp.file_hash for path, fp in cached.items() if fp.file_hash
        }
        by_size: dict[int, list[FileInfo]] = defaultdict(list)
        for item in files:
            by_size[item.file_size].append(item)

        hashes: dict[str, str] = {}
        copy_classes: dict[str, list[FileInfo]] = {}
        aliases: set[str] = set()
        representatives: dict[str, list[VideoFingerprint]] = {}
        work: list[FileInfo] = []
        to_save: list[VideoFingerprint] = []
        hash_updates: list[tuple[str, int, int, str]] = []
        state_lock = threading.Lock()
        completed = 0

        def flush_pending() -> None:
            with state_lock:
                batch = list(to_save)
                to_save.clear()
                updates = list(hash_updates)
                hash_updates.clear()
            if batch:
                self.db.save_video_fingerprints(batch)
            if updates:
                self.db.update_video_file_hashes(updates)

        def store_unlocked(fp: VideoFingerprint, *, from_cache: bool) -> int:
            members = copy_classes.get(fp.path, [fp.file_info])
            expanded: list[VideoFingerprint] = []
            need_preview_items: list[FileInfo] = []
            for item in members:
                previous = cached.get(item.path)
                digest = hashes.get(
                    item.path, previous.file_hash if previous else None
                )
                member = replace(
                    fp,
                    path=item.path,
                    file_size=item.file_size,
                    mtime_ns=item.mtime_ns,
                    file_hash=digest,
                )
                expanded.append(member)
                if previous is None:
                    if from_cache and not member.preview_jpg:
                        need_preview_items.append(item)
                    else:
                        to_save.append(member)
                elif previous.file_hash != digest and digest is not None:
                    hash_updates.append(
                        (item.path, item.file_size, item.mtime_ns, digest)
                    )
            if need_preview_items:
                with_preview = self.db.load_video_fingerprints(
                    [fp.file_info], include_preview=True
                ).get(fp.path)
                preview = with_preview.preview_jpg if with_preview else b""
                for idx, member in enumerate(expanded):
                    if member.file_info in need_preview_items:
                        updated = replace(member, preview_jpg=preview)
                        expanded[idx] = updated
                        to_save.append(updated)
            representatives[fp.path] = expanded
            return len(expanded)

        def store(fp: VideoFingerprint, *, from_cache: bool) -> int:
            batch: list[VideoFingerprint] = []
            updates: list[tuple[str, int, int, str]] = []
            with state_lock:
                count = store_unlocked(fp, from_cache=from_cache)
                if len(to_save) >= _CACHE_WRITE_BATCH:
                    batch = list(to_save)
                    to_save.clear()
                if len(hash_updates) >= _CACHE_WRITE_BATCH * 4:
                    updates = list(hash_updates)
                    hash_updates.clear()
            if batch:
                self.db.save_video_fingerprints(batch)
            if updates:
                self.db.update_video_file_hashes(updates)
            return count

        def exact_bucket(
            bucket: list[FileInfo],
        ) -> tuple[list[list[FileInfo]], dict[str, str]]:
            ordered_bucket = sorted(bucket, key=lambda info: os.path.normcase(info.path))
            return find_exact_copies(
                ordered_bucket,
                cached_hashes,
                self._stop,
                self.logger,
                verify_bytes=False,
                read_chunk_bytes=4 * 1024 * 1024,
                on_error=drive_guard.handle_disconnect,
            )

        def fingerprint_with_retry(
            item: FileInfo, *, direct_io: bool
        ) -> VideoFingerprint:
            attempts = 0
            while True:
                if self._stop.is_set():
                    raise FileChangedError(f"扫描已取消: {item.path}")
                try:
                    if direct_io:
                        with drive_guard.io_lock(item.path):
                            return fingerprint_video(item)
                    return fingerprint_video(item)
                except (*_SCAN_INPUT_ERRORS, *_VIDEO_ERRORS) as exc:
                    if (
                        not self._stop.is_set()
                        and drive_guard.handle_disconnect(item.path, exc)
                    ):
                        attempts += 1
                        if attempts <= _MAX_DISCONNECT_RETRIES:
                            continue
                    raise

        drive_guard.set_flush_callback(flush_pending)
        drive_guard.set_status_callback(
            lambda msg: report(completed, msg)
        )

        buckets = sorted(
            (bucket for bucket in by_size.values() if len(bucket) > 1),
            key=lambda bucket: os.path.normcase(bucket[0].path),
        )
        exact_workers = 1 if sequential_drives else workers
        try:
            if buckets:
                report(0, f"正在核对同体积视频副本（0/{len(buckets)} 组）…")
                with ThreadPoolExecutor(max_workers=exact_workers) as exact_pool:
                    done_buckets = 0
                    for _, future in _bounded_as_completed(
                        exact_pool, buckets, exact_bucket, exact_workers * 2, self._stop
                    ):
                        classes, digests = future.result()
                        hashes.update(digests)
                        for members in classes:
                            leader = next(
                                (item for item in members if item.path in cached),
                                members[0],
                            )
                            copies = [item for item in members if item != leader]
                            copy_classes[leader.path] = [leader, *copies]
                            aliases.update(item.path for item in copies)
                        done_buckets += 1
                        if done_buckets % 5 == 0 or done_buckets == len(buckets):
                            report(
                                0,
                                f"正在核对同体积视频副本（{done_buckets}/{len(buckets)} 组）…",
                            )

            for item in files:
                if self._stop.is_set():
                    break
                if item.path in aliases:
                    continue
                fp = cached.get(item.path)
                if fp is None:
                    work.append(item)
                else:
                    completed += store(fp, from_cache=True)
            report(completed, None)

            if work and not self._stop.is_set():
                work.sort(
                    key=lambda info: (
                        os.path.normcase(os.path.dirname(info.path)),
                        os.path.normcase(os.path.basename(info.path)),
                    )
                )
                extract_started = time.monotonic()
                processed_new = 0
                mode_label = (
                    "机械/USB盘顺序预读" if sequential_drives else "并发解码"
                )

                def record_outcome(
                    item: FileInfo,
                    fp: VideoFingerprint | None,
                    exc: BaseException | None,
                ) -> None:
                    nonlocal completed, processed_new
                    if exc is not None:
                        if isinstance(exc, DriveDisconnectedError):
                            raise exc
                        if isinstance(exc, _SCAN_INPUT_ERRORS):
                            if not self._stop.is_set():
                                raise exc
                        elif isinstance(exc, _VIDEO_ERRORS):
                            message = f"读取失败: {item.path} | {exc}"
                            with state_lock:
                                errors.append(message)
                            self.logger.warning("%s", message)
                        else:
                            raise exc
                    elif fp is not None:
                        store(fp, from_cache=False)

                    delta = len(copy_classes[item.path]) if item.path in copy_classes else 1
                    with state_lock:
                        completed += delta
                        processed_new += 1
                        current = completed
                        new_done = processed_new
                    elapsed = max(0.1, time.monotonic() - extract_started)
                    rate = new_done / elapsed
                    report(
                        current,
                        f"处理视频抽帧指纹 {current}/{len(files)}（{mode_label} · {rate:.1f} 条/秒）",
                    )

                if sequential_drives:
                    prefetcher = SequentialPrefetcher(
                        work,
                        sequential_drives,
                        settings.prefetch_buffer_mb,
                        max(8, workers * 2),
                        drive_guard,
                        self._stop,
                        self.logger,
                    )
                    prefetcher.start()

                    def consume() -> None:
                        while not self._stop.is_set():
                            prefetched = prefetcher.get()
                            if prefetched is None:
                                return
                            fp: VideoFingerprint | None = None
                            exc: BaseException | None = None
                            try:
                                fp = fingerprint_with_retry(
                                    prefetched.file, direct_io=prefetched.direct_io
                                )
                            except BaseException as err:
                                exc = err
                            finally:
                                prefetcher.release(prefetched.budget_bytes)
                            record_outcome(prefetched.file, fp, exc)

                    try:
                        with ThreadPoolExecutor(max_workers=workers) as decode_pool:
                            futures = [
                                decode_pool.submit(consume) for _ in range(workers)
                            ]
                            for future in futures:
                                future.result()
                    finally:
                        prefetcher.close()
                else:
                    with ThreadPoolExecutor(max_workers=workers) as decode_pool:
                        for item, future in _bounded_as_completed(
                            decode_pool,
                            work,
                            lambda file_item: fingerprint_with_retry(
                                file_item, direct_io=False
                            ),
                            workers * 2,
                            self._stop,
                            drain_on_stop=True,
                        ):
                            try:
                                fp = future.result()
                            except BaseException as err:
                                record_outcome(item, None, err)
                            else:
                                record_outcome(item, fp, None)
        finally:
            drive_guard.set_flush_callback(None)
            drive_guard.set_status_callback(None)
            flush_pending()

        return [
            representatives[item.path] for item in files if item.path in representatives
        ]

    def run(
        self,
        folders: list[str],
        progress: Callable[[ScanProgress], None] | None = None,
    ) -> ScanResult:
        """Scan folders for duplicate videos and publish groups atomically."""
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
            force_emit: bool = False,
        ) -> None:
            nonlocal last_emit_at, last_emit_stage
            if not progress or self._stop.is_set():
                return
            now = time.monotonic()
            force = (
                force_emit
                or stage_done
                or stage_index != last_emit_stage
                or current <= 0
                or (total > 0 and current >= total)
            )
            if not force and now - last_emit_at < 0.06:
                return
            last_emit_at = now
            last_emit_stage = stage_index
            stage_key, stage_name = VIDEO_SCAN_STAGES[stage_index]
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

        drive_guard = DriveGuard(
            folders,
            settings.disconnect_wait_seconds,
            self._stop,
            self.logger,
        )
        drive_guard.set_status_callback(
            lambda msg: emit(0, 0, 0, len(folders), msg, force_emit=True)
        )

        emit(0, 0, 0, len(folders), "正在遍历所选目录并索引视频文件…")
        files = discover_videos(
            folders,
            settings.include_subfolders,
            self._stop,
            on_progress=lambda count: emit(
                2, 0, 0, len(folders), f"正在遍历目录，已发现 {count} 条视频…"
            ),
            drive_guard=drive_guard,
        )
        if self._stop.is_set():
            return cancelled_result()
        emit(
            4,
            0,
            len(folders),
            len(folders),
            f"索引完成，共发现 {len(files)} 条视频",
            stage_done=True,
        )
        sequential_drives = resolve_sequential_drives(
            [*folders, *(item.path for item in files)], settings.io_mode
        )
        self.logger.info(
            "Video scan started: %d videos from %d folders (io_mode=%s sequential=%s)",
            len(files),
            len(folders),
            settings.io_mode,
            sorted(sequential_drives),
        )

        emit(4, 1, 0, len(files), "正在复用缓存、核对字节副本并抽取多帧指纹…")

        def report_fingerprints(current: int, custom_message: str | None) -> None:
            msg = custom_message or f"处理视频抽帧指纹 {current}/{len(files)}"
            emit(
                4 + int(56 * current / max(1, len(files))),
                1,
                current,
                len(files),
                msg,
                force_emit=custom_message is not None and "断开连接" in custom_message,
            )

        workers = max(1, min(int(settings.fingerprint_workers), max(1, len(files))))
        classes = self._fingerprint_videos(
            files,
            workers,
            settings,
            sequential_drives,
            drive_guard,
            errors,
            report_fingerprints,
        )
        video_count = sum(map(len, classes))
        if self._stop.is_set():
            return cancelled_result(images=video_count)
        emit(
            60,
            1,
            len(files),
            len(files),
            f"抽帧指纹完成，有效视频 {video_count} 条",
            stage_done=True,
        )
        emit(65, 2, video_count, video_count, "增量视频索引已保存", stage_done=True)

        # Sort representatives by duration for sliding-window vectorized screening.
        classes.sort(key=lambda group: group[0].duration)
        valid = [group[0] for group in classes]
        emit(65, 3, 0, len(valid), "正在按时长、宽高比与多帧 pHash 筛选候选视频对…")
        candidates = _find_video_candidates(
            valid,
            settings,
            self._stop,
            lambda done, found: emit(
                65 + int(10 * done / max(1, len(valid))),
                3,
                done,
                len(valid),
                f"候选检索 {done}/{len(valid)} · 已发现 {found} 对",
            ),
        )
        if self._stop.is_set():
            return cancelled_result(video_count, len(candidates))
        emit(
            75,
            3,
            len(valid),
            len(valid),
            f"候选检索完成，共 {len(candidates)} 对",
            stage_done=True,
        )

        adjacency: dict[int, set[int]] = {}
        verified = 0
        emit(75, 4, 0, len(candidates), f"正在比对 {len(candidates)} 对视频的采样帧序列…")
        if len(candidates) >= _PARALLEL_VERIFY_MIN_PAIRS and workers > 1:
            with ThreadPoolExecutor(max_workers=workers) as verify_pool:
                for (i, j), future in _bounded_as_completed(
                    verify_pool,
                    candidates,
                    lambda pair: compare_video_fingerprints(
                        valid[pair[0]], valid[pair[1]], settings, early_exit=True
                    ),
                    workers * 4,
                    self._stop,
                ):
                    metrics = future.result()
                    if metrics.same:
                        adjacency.setdefault(i, set()).add(j)
                        adjacency.setdefault(j, set()).add(i)
                        self.logger.debug(
                            "VIDEO MATCH | %s | %s | %s",
                            valid[i].path,
                            valid[j].path,
                            metrics.reason,
                        )
                    verified += 1
                    if verified % 50 == 0 or verified == len(candidates):
                        emit(
                            75 + int(19 * verified / max(1, len(candidates))),
                            4,
                            verified,
                            len(candidates),
                            f"帧序列验证 {verified}/{len(candidates)}",
                        )
        else:
            for i, j in candidates:
                if self._stop.is_set():
                    return cancelled_result(video_count, len(candidates), verified)
                metrics = compare_video_fingerprints(
                    valid[i], valid[j], settings, early_exit=True
                )
                if metrics.same:
                    adjacency.setdefault(i, set()).add(j)
                    adjacency.setdefault(j, set()).add(i)
                    self.logger.debug(
                        "VIDEO MATCH | %s | %s | %s",
                        valid[i].path,
                        valid[j].path,
                        metrics.reason,
                    )
                verified += 1
                if verified % 10 == 0 or verified == len(candidates):
                    emit(
                        75 + int(19 * verified / max(1, len(candidates))),
                        4,
                        verified,
                        len(candidates),
                        f"帧序列验证 {verified}/{len(candidates)}",
                    )
        if self._stop.is_set():
            return cancelled_result(video_count, len(candidates), verified)
        emit(
            94,
            4,
            verified,
            len(candidates),
            f"帧序列验证完成，共比对 {verified} 对",
            stage_done=True,
        )

        emit(94, 5, 0, len(valid), "正在构建保守安全分组并按清晰度排序…")
        ordered_indices = sorted(
            range(len(valid)), key=lambda idx: video_quality_key(valid[idx])
        )
        quality_ranks = [0] * len(valid)
        for rank, idx in enumerate(ordered_indices):
            quality_ranks[idx] = rank
        groups = build_safe_groups(adjacency, quality_ranks, self._stop)
        grouped = {i for group in groups for i in group}
        groups.extend(
            [i]
            for i, copies in enumerate(classes)
            if len(copies) > 1 and i not in grouped
        )
        if self._stop.is_set():
            return cancelled_result(video_count, len(candidates), verified)

        drive_guard.set_status_callback(
            lambda msg: emit(94, 5, 0, max(1, len(groups)), msg, force_emit=True)
        )
        publish: list[list[VideoFingerprint]] = []
        for index, group in enumerate(groups, 1):
            members = sorted(
                (fp for i in group for fp in classes[i]),
                key=video_quality_key,
                reverse=True,
            )
            for fp in members:
                if self._stop.is_set():
                    return cancelled_result(video_count, len(candidates), verified)
                while True:
                    try:
                        require_unchanged(fp.file_info)
                        break
                    except OSError as exc:
                        if drive_guard.handle_disconnect(fp.path, exc):
                            continue
                        raise
            publish.append(members)
            emit(
                94 + int(5 * index / max(1, len(groups))),
                5,
                index,
                len(groups),
                f"核对分组 {index}/{len(groups)}",
            )

        if not self.db.replace_video_groups(publish, self._stop):
            return cancelled_result(video_count, len(candidates), verified)

        if all(is_drive_online(drive_root_key(folder)) for folder in folders):
            try:
                self.db.prune_missing_videos(
                    folders,
                    settings.include_subfolders,
                    {item.path for item in files},
                    self.logger,
                    self._stop,
                )
            except sqlite3.Error as exc:
                self.logger.warning("Orphan video cache cleanup failed: %s", exc)
        else:
            self.logger.warning(
                "Skipping orphan video cache cleanup because a scan root drive is offline"
            )

        emit(
            100,
            5,
            len(groups),
            len(groups),
            f"完成：{len(groups)} 组重复视频待审核",
            stage_done=True,
        )
        self.logger.info(
            "Video scan finished: videos=%d candidates=%d verified=%d groups=%d errors=%d",
            video_count,
            len(candidates),
            verified,
            len(groups),
            len(errors),
        )
        return ScanResult(video_count, len(candidates), verified, len(groups), errors)
