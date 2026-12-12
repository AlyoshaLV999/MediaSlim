"""Storage-aware sequential prefetching and USB/HDD disconnect recovery."""

from __future__ import annotations

import ctypes
import errno
import logging
import os
import sys
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import NamedTuple

from mediaslim.dedupe.filesystem import FileInfo

_PREFETCH_CHUNK_BYTES = 4 * 1024 * 1024
_DEFAULT_MAX_PREFETCH_FILE_BYTES = 64 * 1024 * 1024
_MIN_PREFETCH_FILE_BYTES = 8 * 1024 * 1024
_RECONNECT_PACING_SECONDS = 0.02

_DRIVE_REMOVABLE = 2
_DRIVE_FIXED = 3
_DRIVE_REMOTE = 4
_DRIVE_CDROM = 5

_BUS_NAMES: dict[int, str] = {
    0: "Unknown",
    1: "Scsi",
    2: "Atapi",
    3: "Ata",
    4: "1394",
    5: "Ssa",
    6: "Fibre",
    7: "Usb",
    8: "RAID",
    9: "iScsi",
    10: "Sas",
    11: "Sata",
    12: "Sd",
    13: "Mmc",
    17: "NVMe",
}

_DISCONNECT_WINERRORS: frozenset[int] = frozenset(
    {15, 20, 21, 23, 27, 31, 55, 433, 1005, 1117, 1167}
)
_DISCONNECT_ERRNOS: frozenset[int] = frozenset(
    {errno.EINVAL, errno.EIO, errno.ENODEV, errno.ENXIO, errno.ENOENT}
)


@dataclass(frozen=True, slots=True)
class DriveProfile:
    """Hardware I/O characteristics detected for one storage volume."""

    drive_root: str
    bus_type: str
    seek_penalty: bool | None
    drive_type: int
    is_sequential_preferred: bool


class DriveDisconnectedError(OSError):
    """Raised when a storage volume disconnects and does not reconnect in time."""

    def __init__(self, drive_root: str, message: str) -> None:
        super().__init__(errno.ENODEV, message)
        self.drive_root = drive_root


class PrefetchedFile(NamedTuple):
    """Queue item handed from the disk prefetcher to a CPU decode worker."""

    file: FileInfo
    budget_bytes: int
    direct_io: bool


_PROFILE_LOCK = threading.Lock()
_DRIVE_PROFILE_CACHE: dict[str, DriveProfile] = {}


def drive_root_key(path: str) -> str:
    """Return a normalized volume root key such as ``F:\\`` on Windows or ``/``."""
    drive, _ = os.path.splitdrive(os.path.abspath(path))
    if drive:
        return drive.upper() + os.sep
    return os.sep


def is_drive_online(drive_root: str) -> bool:
    """Return whether a volume root currently responds to filesystem stat."""
    try:
        os.stat(drive_root)
    except OSError:
        return False
    return True


def _query_windows_drive_profile(drive_root: str) -> DriveProfile:
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetDriveTypeW.restype = wintypes.UINT

    drive_type = int(kernel32.GetDriveTypeW(drive_root))
    bus_type = "Unknown"
    seek_penalty: bool | None = None

    if len(drive_root) >= 2 and drive_root[1] == ":":
        device_path = f"\\\\.\\{drive_root[0]}:"
        handle = kernel32.CreateFileW(
            device_path,
            0,
            0x00000001 | 0x00000002,  # FILE_SHARE_READ | FILE_SHARE_WRITE
            None,
            3,  # OPEN_EXISTING
            0,
            None,
        )
        invalid_handle = wintypes.HANDLE(-1).value
        if handle != invalid_handle:
            try:
                ioctl_storage_query = 0x002D1400

                class _StoragePropertyQuery(ctypes.Structure):
                    _fields_ = [
                        ("PropertyId", wintypes.DWORD),
                        ("QueryType", wintypes.DWORD),
                        ("AdditionalParameters", ctypes.c_byte * 1),
                    ]

                class _SeekPenaltyDesc(ctypes.Structure):
                    _fields_ = [
                        ("Version", wintypes.DWORD),
                        ("Size", wintypes.DWORD),
                        ("IncursSeekPenalty", wintypes.BOOLEAN),
                    ]

                class _DeviceDesc(ctypes.Structure):
                    _fields_ = [
                        ("Version", wintypes.DWORD),
                        ("Size", wintypes.DWORD),
                        ("DeviceType", ctypes.c_ubyte),
                        ("DeviceTypeModifier", ctypes.c_ubyte),
                        ("RemovableMedia", ctypes.c_ubyte),
                        ("CommandQueueing", ctypes.c_ubyte),
                        ("VendorIdOffset", wintypes.DWORD),
                        ("ProductIdOffset", wintypes.DWORD),
                        ("ProductRevisionOffset", wintypes.DWORD),
                        ("SerialNumberOffset", wintypes.DWORD),
                        ("BusType", wintypes.DWORD),
                        ("RawPropertiesLength", wintypes.DWORD),
                        ("RawDeviceProperties", ctypes.c_ubyte * 1024),
                    ]

                bytes_returned = wintypes.DWORD()
                seek_query = _StoragePropertyQuery(7, 0)
                seek_desc = _SeekPenaltyDesc()
                if kernel32.DeviceIoControl(
                    handle,
                    ioctl_storage_query,
                    ctypes.byref(seek_query),
                    ctypes.sizeof(seek_query),
                    ctypes.byref(seek_desc),
                    ctypes.sizeof(seek_desc),
                    ctypes.byref(bytes_returned),
                    None,
                ):
                    seek_penalty = bool(seek_desc.IncursSeekPenalty)

                dev_query = _StoragePropertyQuery(0, 0)
                dev_desc = _DeviceDesc()
                if kernel32.DeviceIoControl(
                    handle,
                    ioctl_storage_query,
                    ctypes.byref(dev_query),
                    ctypes.sizeof(dev_query),
                    ctypes.byref(dev_desc),
                    ctypes.sizeof(dev_desc),
                    ctypes.byref(bytes_returned),
                    None,
                ):
                    bus_type = _BUS_NAMES.get(int(dev_desc.BusType), str(dev_desc.BusType))
            finally:
                kernel32.CloseHandle(handle)

    is_sequential = (
        bus_type == "Usb"
        or seek_penalty is True
        or drive_type in (_DRIVE_REMOVABLE, _DRIVE_REMOTE, _DRIVE_CDROM)
        or (seek_penalty is None and bus_type != "NVMe")
    )
    if bus_type == "NVMe":
        is_sequential = False
    elif seek_penalty is False and bus_type != "Usb" and drive_type == _DRIVE_FIXED:
        is_sequential = False

    return DriveProfile(
        drive_root=drive_root,
        bus_type=bus_type,
        seek_penalty=seek_penalty,
        drive_type=drive_type,
        is_sequential_preferred=is_sequential,
    )


def detect_drive_profile(path: str) -> DriveProfile:
    """Detect and cache storage hardware characteristics for ``path``."""
    root = drive_root_key(path)
    with _PROFILE_LOCK:
        cached = _DRIVE_PROFILE_CACHE.get(root)
    if cached is not None:
        return cached

    if sys.platform == "win32":
        try:
            profile = _query_windows_drive_profile(root)
        except OSError:
            profile = DriveProfile(root, "Unknown", None, 0, True)
    else:
        profile = DriveProfile(root, "Unknown", None, 0, False)

    with _PROFILE_LOCK:
        _DRIVE_PROFILE_CACHE[root] = profile
    return profile


def resolve_sequential_drives(paths: Iterable[str], io_mode: str) -> set[str]:
    """Return the set of volume roots that should use sequential I/O protection."""
    roots = {drive_root_key(path) for path in paths}
    if io_mode == "ssd":
        return set()
    if io_mode == "hdd":
        return roots
    return {
        root for root in roots if detect_drive_profile(root).is_sequential_preferred
    }


def is_disconnect_error(exc: BaseException, path: str) -> bool:
    """Return True when ``exc`` reflects a disconnected/vanished storage volume."""
    if isinstance(exc, DriveDisconnectedError):
        return True
    if isinstance(exc, OSError):
        winerror = getattr(exc, "winerror", None)
        if winerror in _DISCONNECT_WINERRORS:
            return True
        if exc.errno in _DISCONNECT_ERRNOS and not is_drive_online(drive_root_key(path)):
            return True
    return not is_drive_online(drive_root_key(path))


class DriveGuard:
    """Coordinate cache flushing, disconnect detection, and reconnect recovery."""

    def __init__(
        self,
        required_folders: Iterable[str],
        timeout_seconds: int,
        stop_event: threading.Event,
        logger: logging.Logger,
        *,
        on_flush: Callable[[], None] | None = None,
        on_status: Callable[[str], None] | None = None,
        poll_interval: float = 1.5,
        stabilize_seconds: float = 3.0,
    ) -> None:
        self.timeout_seconds = max(0, int(timeout_seconds))
        self.stop_event = stop_event
        self.logger = logger
        self._on_flush = on_flush
        self._on_status = on_status
        self.poll_interval = max(0.05, float(poll_interval))
        self.stabilize_seconds = max(0.0, float(stabilize_seconds))

        self._folders_by_drive: dict[str, tuple[str, ...]] = {}
        grouped: dict[str, list[str]] = defaultdict(list)
        for folder in required_folders:
            if os.path.exists(folder):
                grouped[drive_root_key(folder)].append(folder)
        for root, items in grouped.items():
            self._folders_by_drive[root] = tuple(dict.fromkeys(items))

        self._meta_lock = threading.Lock()
        self._io_locks: dict[str, threading.Lock] = {}
        self._wait_locks: dict[str, threading.Lock] = {}
        self._reconnected_drives: set[str] = set()

    def set_flush_callback(self, callback: Callable[[], None] | None) -> None:
        with self._meta_lock:
            self._on_flush = callback

    def set_status_callback(self, callback: Callable[[str], None] | None) -> None:
        with self._meta_lock:
            self._on_status = callback

    def io_lock(self, path: str) -> threading.Lock:
        """Return a per-drive lock used to serialize large-file direct seeks."""
        root = drive_root_key(path)
        with self._meta_lock:
            lock = self._io_locks.get(root)
            if lock is None:
                lock = threading.Lock()
                self._io_locks[root] = lock
            return lock

    def _wait_lock(self, drive_root: str) -> threading.Lock:
        with self._meta_lock:
            lock = self._wait_locks.get(drive_root)
            if lock is None:
                lock = threading.Lock()
                self._wait_locks[drive_root] = lock
            return lock

    def pacing_delay(self, path: str) -> float:
        """Return a gentle inter-file delay after a volume has recovered once."""
        root = drive_root_key(path)
        with self._meta_lock:
            return _RECONNECT_PACING_SECONDS if root in self._reconnected_drives else 0.0

    def _all_targets_online(self, drive_root: str) -> bool:
        if not is_drive_online(drive_root):
            return False
        required = self._folders_by_drive.get(drive_root, ())
        return all(os.path.isdir(folder) for folder in required)

    def _emit_status(self, message: str) -> None:
        with self._meta_lock:
            callback = self._on_status
        if callback is not None:
            try:
                callback(message)
            except Exception:
                self.logger.debug("Disconnect status callback failed", exc_info=True)

    def _flush_progress(self) -> None:
        with self._meta_lock:
            callback = self._on_flush
        if callback is not None:
            try:
                callback()
            except Exception as exc:
                self.logger.warning("Progress flush during disconnect failed: %s", exc)

    def _sleep_interruptible(self, seconds: float) -> bool:
        """Sleep up to ``seconds`` in short steps; return False if stop was requested."""
        remaining = max(0.0, seconds)
        while remaining > 0.0:
            if self.stop_event.is_set():
                return False
            step = min(0.25, remaining)
            if self.stop_event.wait(step):
                return False
            remaining -= step
        return not self.stop_event.is_set()

    def handle_disconnect(self, path: str, exc: BaseException) -> bool:
        """Wait for drive reconnection if ``exc`` was caused by a volume drop.

        Returns True when the drive recovered and the caller should retry;
        returns False when ``exc`` is an ordinary file error or stop was requested.
        Raises ``DriveDisconnectedError`` when the reconnect timeout expires.
        """
        if not is_disconnect_error(exc, path):
            return False
        return self.wait_for_drive(drive_root_key(path))

    def wait_for_drive(self, drive_root: str) -> bool:
        """Pause, flush completed progress, and wait for ``drive_root`` to return."""
        with self._wait_lock(drive_root):
            if self.stop_event.is_set():
                return False
            if self._all_targets_online(drive_root):
                return True

            self._flush_progress()
            self.logger.warning(
                "Storage volume disconnected: %s (wait_timeout=%ds)",
                drive_root,
                self.timeout_seconds,
            )

            if self.timeout_seconds <= 0:
                raise DriveDisconnectedError(
                    drive_root,
                    f"磁盘 {drive_root} 断开连接，已保存当前进度。重新连接后可继续扫描。",
                )

            started = time.monotonic()
            deadline = started + self.timeout_seconds
            last_emit = 0.0
            while not self.stop_event.is_set():
                now = time.monotonic()
                elapsed = int(now - started)
                if now - last_emit >= 1.0:
                    last_emit = now
                    self._emit_status(
                        f"检测到磁盘 {drive_root} 断开连接，已暂停读取并保存进度，"
                        f"正在等待重连（{elapsed}/{self.timeout_seconds} 秒）…"
                    )

                if self._all_targets_online(drive_root):
                    self._emit_status(
                        f"磁盘 {drive_root} 已重新连接，等待文件系统稳定后继续扫描…"
                    )
                    if not self._sleep_interruptible(self.stabilize_seconds):
                        return False
                    if self._all_targets_online(drive_root):
                        with self._meta_lock:
                            self._reconnected_drives.add(drive_root)
                        self.logger.info(
                            "Storage volume reconnected and stabilized: %s", drive_root
                        )
                        return True

                if now >= deadline:
                    break
                if not self._sleep_interruptible(min(self.poll_interval, max(0.05, deadline - now))):
                    return False

            if self.stop_event.is_set():
                return False
            raise DriveDisconnectedError(
                drive_root,
                f"磁盘 {drive_root} 断开连接超过 {self.timeout_seconds} 秒，"
                "已安全保存当前已完成的指纹缓存；重连后再次扫描将自动续扫。",
            )


class SequentialPrefetcher:
    """One-reader-per-HDD producer that warms OS page cache sequentially for CPU workers."""

    def __init__(
        self,
        files: Sequence[FileInfo],
        sequential_drives: set[str],
        prefetch_buffer_mb: int,
        max_inflight: int,
        drive_guard: DriveGuard,
        stop_event: threading.Event,
        logger: logging.Logger,
    ) -> None:
        self._sequential_drives = sequential_drives
        self._budget_bytes = max(32, int(prefetch_buffer_mb)) * 1024 * 1024
        self._max_file_bytes = min(
            _DEFAULT_MAX_PREFETCH_FILE_BYTES,
            max(_MIN_PREFETCH_FILE_BYTES, self._budget_bytes // 2),
        )
        self._max_inflight = max(2, int(max_inflight))
        self._drive_guard = drive_guard
        self._stop = stop_event
        self._logger = logger

        self._cond = threading.Condition()
        self._ready: deque[PrefetchedFile] = deque()
        self._inflight_bytes = 0
        self._inflight_count = 0
        self._active_producers = 0
        self._fatal_error: BaseException | None = None
        self._closed = False
        self._threads: list[threading.Thread] = []

        by_drive: dict[str, list[FileInfo]] = defaultdict(list)
        passthrough: list[FileInfo] = []
        for item in files:
            root = drive_root_key(item.path)
            if root in sequential_drives:
                by_drive[root].append(item)
            else:
                passthrough.append(item)

        self._batches: list[tuple[str, list[FileInfo], bool]] = []
        for root, items in by_drive.items():
            self._batches.append((root, items, True))
        if passthrough:
            self._batches.append(("__direct__", passthrough, False))

    def start(self) -> None:
        with self._cond:
            self._active_producers = len(self._batches)
            if self._active_producers == 0:
                self._cond.notify_all()
                return

        for label, items, sequential in self._batches:
            thread = threading.Thread(
                target=self._produce,
                args=(items, sequential),
                name=f"Prefetch-{label}",
                daemon=True,
            )
            self._threads.append(thread)
            thread.start()

    def _should_abort(self) -> bool:
        return self._closed or self._stop.is_set() or self._fatal_error is not None

    def _acquire_slot(self, budget: int) -> bool:
        with self._cond:
            while not self._should_abort():
                fits_count = self._inflight_count < self._max_inflight
                fits_bytes = (
                    self._inflight_bytes + budget <= self._budget_bytes
                    or self._inflight_count == 0
                )
                if fits_count and fits_bytes:
                    self._inflight_bytes += budget
                    self._inflight_count += 1
                    return True
                self._cond.wait(timeout=0.2)
            return False

    def _enqueue(self, item: PrefetchedFile) -> None:
        with self._cond:
            self._ready.append(item)
            self._cond.notify_all()

    def _warm_file(self, file: FileInfo, buf: bytearray) -> None:
        while not self._should_abort():
            try:
                with open(file.path, "rb") as stream:
                    while not self._should_abort():
                        if stream.readinto(buf) == 0:
                            return
                return
            except OSError as exc:
                if self._drive_guard.handle_disconnect(file.path, exc):
                    continue
                # Ordinary read/permission errors are handled in the decode worker.
                self._logger.debug("Prefetch skipped %s: %s", file.path, exc)
                return

    def _produce(self, items: list[FileInfo], sequential: bool) -> None:
        buf = bytearray(_PREFETCH_CHUNK_BYTES) if sequential else bytearray()
        try:
            for item in items:
                if self._should_abort():
                    break
                if not sequential or item.file_size > self._max_file_bytes:
                    if not self._acquire_slot(0):
                        break
                    self._enqueue(PrefetchedFile(item, 0, direct_io=sequential))
                    continue

                budget = max(0, int(item.file_size))
                if not self._acquire_slot(budget):
                    break
                try:
                    self._warm_file(item, buf)
                except BaseException as exc:
                    self.release(budget)
                    with self._cond:
                        if self._fatal_error is None:
                            self._fatal_error = exc
                        self._cond.notify_all()
                    return

                if self._should_abort():
                    self.release(budget)
                    break
                self._enqueue(PrefetchedFile(item, budget, direct_io=False))

                delay = self._drive_guard.pacing_delay(item.path)
                if delay > 0.0:
                    self._stop.wait(delay)
        finally:
            with self._cond:
                self._active_producers -= 1
                self._cond.notify_all()

    def get(self) -> PrefetchedFile | None:
        """Pop the next ready file, blocking until available or finished."""
        with self._cond:
            while True:
                if self._fatal_error is not None:
                    raise self._fatal_error
                if self._closed or self._stop.is_set():
                    return None
                if self._ready:
                    return self._ready.popleft()
                if self._active_producers == 0:
                    return None
                self._cond.wait(timeout=0.2)

    def release(self, budget_bytes: int) -> None:
        """Return reserved prefetch budget after a worker finishes processing a file."""
        with self._cond:
            self._inflight_bytes = max(0, self._inflight_bytes - max(0, budget_bytes))
            self._inflight_count = max(0, self._inflight_count - 1)
            self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        for thread in self._threads:
            thread.join(timeout=2.0)
