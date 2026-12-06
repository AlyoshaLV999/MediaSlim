"""Filesystem snapshots shared by discovery, comparison, and deletion."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from typing import BinaryIO, NamedTuple


class FileInfo(NamedTuple):
    """A regular file's discovery path, size, and nanosecond modification time."""

    path: str
    file_size: int
    mtime_ns: int


class FileChangedError(OSError):
    """A path or open file no longer agrees with its discovery snapshot."""


def is_reparse_point(info: os.stat_result) -> bool:
    """Recognize Windows junctions and other directory aliases."""
    return bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _matches(info: os.stat_result, expected: FileInfo) -> bool:
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_size == expected.file_size
        and info.st_mtime_ns == expected.mtime_ns
    )


def read_file_info(path: str) -> FileInfo:
    """Read a regular file snapshot without following a file symlink."""
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode) or is_reparse_point(info):
        raise FileChangedError(f"不是可处理的普通文件: {path}")
    return FileInfo(path, info.st_size, info.st_mtime_ns)


def require_unchanged(expected: FileInfo) -> None:
    """Reject missing, replaced with a non-file, or modified paths."""
    if read_file_info(expected.path) != expected:
        raise FileChangedError(f"文件已变化，请重新扫描: {expected.path}")


@contextmanager
def open_checked(expected: FileInfo) -> Iterator[BinaryIO]:
    """Read from one descriptor and detect metadata changes during the read."""
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(expected.path, flags), "rb") as stream:
        if not _matches(os.fstat(stream.fileno()), expected):
            raise FileChangedError(f"文件已变化，请重新扫描: {expected.path}")
        yield stream
        if not _matches(os.fstat(stream.fileno()), expected):
            raise FileChangedError(f"读取期间文件已变化: {expected.path}")
