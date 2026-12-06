"""Session-scoped, memory-mappable pixels for fast image comparison regions."""
from __future__ import annotations

import mmap
import os
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Protocol

BYTES_PER_PIXEL = 4
MAX_PAIR_CACHE_BYTES = 2 * 1024**3
MIN_FREE_AFTER_CACHE = 512 * 1024**2
CACHE_DECODE_TIMEOUT = 180


class CacheControl(Protocol):
    """Small cancellation contract shared with the Qt background worker."""

    def isInterruptionRequested(self) -> bool: ...


def file_identity(paths: tuple[Path, Path]) -> tuple[tuple[Path, int, int, int, int], ...]:
    """Identify both input versions so a changed file cannot reuse stale pixels."""
    return tuple((path, (stat := path.stat()).st_dev, stat.st_ino,
                  stat.st_size, stat.st_mtime_ns) for path in paths)


class ImagePixelCache:
    """Keep up to one image pair as temporary RGBA files; release on view change.

    Workers using this cache must finish before close(), including a worker
    decoding a file into the cache. No large decoded image is retained in RAM.
    """

    def __init__(self, paths: tuple[Path, Path], sizes: tuple[tuple[int, int], tuple[int, int]],
                 identity: tuple[tuple[Path, int, int, int, int], ...]) -> None:
        self.paths = paths
        self.sizes = sizes
        self.identity = identity
        self._directory = tempfile.TemporaryDirectory(prefix="transcode_compare_")
        self._files: list[Path | None] = [None, None]
        self._lock = threading.Lock()

    def capacity_error(self) -> str | None:
        """Limit temporary storage, without imposing a source image pixel limit."""
        required = sum(width * height * BYTES_PER_PIXEL for width, height in self.sizes)
        if required > MAX_PAIR_CACHE_BYTES:
            return "缓存所需空间超过 2 GiB，将按需解码局部图像"
        if shutil.disk_usage(self._directory.name).free < required + MIN_FREE_AFTER_CACHE:
            return "临时磁盘空间不足，将按需解码局部图像"
        return None

    def build(self, worker: CacheControl) -> None:
        """Decode each source once to RGBA, publishing only complete unchanged files."""
        for index, ((width, height), source) in enumerate(zip(self.sizes, self.paths)):
            if worker.isInterruptionRequested():
                raise InterruptedError
            if file_identity(self.paths) != self.identity:
                raise RuntimeError("对比文件已变化，缓存已取消")
            partial = Path(self._directory.name) / f"{index}.part"
            complete = Path(self._directory.name) / f"{index}.rgba"
            try:
                with partial.open("wb") as output, tempfile.TemporaryFile() as errors:
                    process = subprocess.Popen(
                        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
                         "-i", str(source), "-map", "0:v:0", "-frames:v", "1",
                         "-pix_fmt", "rgba", "-f", "rawvideo", "pipe:1"],
                        stdout=output, stderr=errors,
                    )
                    deadline = time.monotonic() + CACHE_DECODE_TIMEOUT
                    try:
                        while process.poll() is None:
                            if worker.isInterruptionRequested():
                                raise InterruptedError
                            if time.monotonic() >= deadline:
                                raise RuntimeError(f"缓存解码超时：{source.name}")
                            try:
                                process.wait(timeout=.1)
                            except subprocess.TimeoutExpired:
                                pass
                        if process.returncode:
                            errors.seek(0)
                            message = errors.read().decode(errors="replace")
                            raise RuntimeError(f"缓存解码失败：{source.name}：{message[-300:]}")
                    finally:
                        if process.poll() is None:
                            process.kill()
                        process.wait()
                if worker.isInterruptionRequested():
                    raise InterruptedError
                if partial.stat().st_size != width * height * BYTES_PER_PIXEL:
                    raise RuntimeError(f"缓存图像尺寸不符：{source.name}")
                if file_identity(self.paths) != self.identity:
                    raise RuntimeError("对比文件已变化，缓存已取消")
                os.replace(partial, complete)
                with self._lock:
                    self._files[index] = complete
            finally:
                partial.unlink(missing_ok=True)

    @property
    def ready(self) -> bool:
        with self._lock:
            return all(self._files)

    @contextmanager
    def mapped(self, index: int) -> Iterator[memoryview | None]:
        """Expose immutable native pixels without reading the whole file into RAM."""
        with self._lock:
            path = self._files[index]
        if path is None:
            yield None
            return
        with path.open("rb") as source, mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ) as mapping:
            pixels = memoryview(mapping)
            try:
                yield pixels
            finally:
                pixels.release()

    def close(self) -> None:
        """Remove temporary data after all workers referencing this cache finish."""
        self._directory.cleanup()
