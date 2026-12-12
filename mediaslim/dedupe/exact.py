"""Classify exact copies before decoding; digests select byte comparisons."""

from __future__ import annotations

import hashlib
import logging
import os
import threading
from collections import defaultdict
from collections.abc import Callable, Mapping

from .filesystem import FileInfo, open_checked

_SAMPLE_BYTES = 16 * 1024
_READ_BYTES = 1024 * 1024


def _run_with_reconnect(
    path: str,
    action: Callable[[], object],
    on_error: Callable[[OSError, str], bool] | None,
):
    while True:
        try:
            return action()
        except OSError as exc:
            if on_error is not None and on_error(exc, path):
                continue
            raise


def _sample_hash(item: FileInfo) -> str:
    digest = hashlib.blake2b()
    with open_checked(item) as stream:
        if item.file_size <= 3 * _SAMPLE_BYTES:
            digest.update(stream.read())
        else:
            for offset in (
                0,
                (item.file_size - _SAMPLE_BYTES) // 2,
                item.file_size - _SAMPLE_BYTES,
            ):
                stream.seek(offset)
                digest.update(stream.read(_SAMPLE_BYTES))
    return digest.hexdigest()


def _full_hash(
    item: FileInfo,
    stop: threading.Event,
    chunk_bytes: int = _READ_BYTES,
) -> str | None:
    digest = hashlib.blake2b()
    with open_checked(item) as stream:
        while chunk := stream.read(chunk_bytes):
            if stop.is_set():
                return None
            digest.update(chunk)
    return digest.hexdigest()


def _same_bytes(
    a: FileInfo,
    b: FileInfo,
    stop: threading.Event,
    chunk_bytes: int = _READ_BYTES,
) -> bool:
    with open_checked(a) as left, open_checked(b) as right:
        left_stat = os.fstat(left.fileno())
        right_stat = os.fstat(right.fileno())
        if left_stat.st_ino and os.path.samestat(left_stat, right_stat):
            return True
        while not stop.is_set():
            chunk = left.read(chunk_bytes)
            if chunk != right.read(chunk_bytes):
                return False
            if not chunk:
                return True
    return False


def find_exact_copies(
    files: list[FileInfo],
    cached_hashes: Mapping[str, str],
    stop: threading.Event,
    logger: logging.Logger,
    *,
    verify_bytes: bool = True,
    read_chunk_bytes: int = _READ_BYTES,
    on_error: Callable[[OSError, str], bool] | None = None,
) -> tuple[list[list[FileInfo]], dict[str, str]]:
    """Split one size bucket into byte-confirmed classes and return computed hashes."""
    chunk_bytes = max(64 * 1024, int(read_chunk_bytes))
    sampled: dict[str, list[FileInfo]] = defaultdict(list)
    hashes: dict[str, str] = {}
    if all(item.path in cached_hashes for item in files):
        subsets = [(None, files)]
    else:
        for item in files:
            if stop.is_set():
                return [], hashes
            try:
                digest_sample = _run_with_reconnect(
                    item.path, lambda i=item: _sample_hash(i), on_error
                )
                sampled[digest_sample].append(item)
            except OSError as exc:
                logger.warning("File sampling failed: %s | %s", item.path, exc)
        subsets = [
            (digest, bucket) for digest, bucket in sampled.items() if len(bucket) > 1
        ]

    by_digest: dict[str, list[FileInfo]] = defaultdict(list)
    for sample, subset in subsets:
        for item in subset:
            if stop.is_set():
                return [], hashes
            try:
                digest = cached_hashes.get(item.path)
                if digest is None:
                    digest = (
                        sample
                        if item.file_size <= 3 * _SAMPLE_BYTES
                        else _run_with_reconnect(
                            item.path,
                            lambda i=item: _full_hash(i, stop, chunk_bytes),
                            on_error,
                        )
                    )
                if digest is not None:
                    hashes[item.path] = digest
                    by_digest[digest].append(item)
            except OSError as exc:
                logger.warning("File hashing failed: %s | %s", item.path, exc)

    matches: list[list[FileInfo]] = []
    for bucket in by_digest.values():
        if len(bucket) < 2:
            continue
        if not verify_bytes:
            matches.append(list(bucket))
            continue
        classes: list[list[FileInfo]] = []
        for item in bucket:
            if stop.is_set():
                return [], hashes
            for group in classes:
                try:
                    same = _run_with_reconnect(
                        item.path,
                        lambda g=group[0], i=item: _same_bytes(g, i, stop, chunk_bytes),
                        on_error,
                    )
                    if same:
                        group.append(item)
                        break
                except OSError as exc:
                    logger.warning(
                        "Byte comparison failed: %s | %s | %s",
                        group[0].path,
                        item.path,
                        exc,
                    )
            else:
                classes.append([item])
        matches.extend(group for group in classes if len(group) > 1)
    return matches, hashes
