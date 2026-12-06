"""Resolve unified user data paths, run logging, and zero-loss legacy migration."""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import sys
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from tempfile import NamedTemporaryFile, mkdtemp
from typing import TYPE_CHECKING
from uuid import uuid4

from PySide6.QtCore import QLockFile, QThread

if TYPE_CHECKING:
    from collections.abc import Iterator

APP_ID = "MediaSlim"
DATABASE_NAME = "data.db"
SETTINGS_NAME = "settings.json"
QUEUE_NAME = "queue.json"
LEGACY_PICMATCH_DIR = "Picmatch"
LEGACY_PICMATCH_SETTINGS = "picmatch_settings.json"
LEGACY_TRANSCODE_DIR = "VideoTranscode"

_MAX_LOG_BYTES = 4 * 1024 * 1024
_BACKUP_COUNT = 3


def _absolute_env(name: str, fallback: Path) -> Path:
    value = os.environ.get(name)
    if value:
        candidate = Path(value)
        if candidate.is_absolute():
            return candidate
    return fallback


def _platform_data_root(app_name: str, *, linux_lower: bool = False) -> Path:
    home = Path.home()
    if sys.platform == "win32":
        base = _absolute_env("LOCALAPPDATA", home / "AppData" / "Local")
        return base / app_name
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / app_name
    base = _absolute_env("XDG_DATA_HOME", home / ".local" / "share")
    return base / (app_name.lower() if linux_lower else app_name)


@dataclass(frozen=True, slots=True)
class RuntimePaths:
    """Stable per-user locations for all persistent MediaSlim application state."""

    root: Path

    @classmethod
    def for_current_user(cls) -> RuntimePaths:
        """Resolve the platform's per-user application data directory."""
        return cls(_platform_data_root(APP_ID, linux_lower=True))

    @property
    def database(self) -> Path:
        return self.root / DATABASE_NAME

    @property
    def settings(self) -> Path:
        return self.root / SETTINGS_NAME

    @property
    def queue(self) -> Path:
        return self.root / QUEUE_NAME

    @property
    def checkpoints(self) -> Path:
        return self.root / "checkpoints"

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    @property
    def default_output(self) -> Path:
        return self.root / "output"

    @contextmanager
    def prepare(
        self,
        legacy_picmatch: Path | None = None,
        legacy_transcode: Path | None = None,
    ) -> Iterator[list[str]]:
        """Initialize the workspace and import legacy data once under a startup lock."""
        self.logs.mkdir(parents=True, exist_ok=True)
        lock = QLockFile(str(self.root / "startup.lock"))
        lock.setStaleLockTime(0)
        if not lock.tryLock(0):
            raise OSError("无法锁定数据目录。请等待另一个 MediaSlim 实例完成启动后重试。")
        try:
            marker = self.root / ".migration-v1"
            picmatch_root = legacy_picmatch if legacy_picmatch is not None else legacy_picmatch_root()
            transcode_root = legacy_transcode if legacy_transcode is not None else legacy_transcode_root()
            migrated = [] if marker.exists() else self._migrate(picmatch_root, transcode_root)
            yield migrated
            if not marker.exists():
                marker.touch(exist_ok=True)
        finally:
            lock.unlock()

    def _migrate(self, picmatch_root: Path, transcode_root: Path) -> list[str]:
        migrated: list[str] = []

        # 1. Zero-loss SQLite backup from PicMatch.
        legacy_db = picmatch_root / DATABASE_NAME
        if not self.database.exists() and not self.database.is_symlink():
            if legacy_db.exists():
                if not legacy_db.is_file():
                    raise OSError(f"旧版数据库不是普通文件：{legacy_db}")
                if _copy_once(legacy_db, self.database, database=True):
                    migrated.append("Picmatch 图像去重数据库 (data.db)")

        # 2. Merge VideoTranscode + PicMatch settings if MediaSlim settings don't exist yet.
        if not self.settings.exists() and not self.settings.is_symlink():
            merged_settings = _load_merged_legacy_settings(
                transcode_root / SETTINGS_NAME,
                picmatch_root / LEGACY_PICMATCH_SETTINGS,
            )
            if merged_settings is not None:
                _write_json_atomic(self.settings, merged_settings)
                migrated.append("用户配置 (settings.json)")

        # 3. Copy VideoTranscode queue snapshot.
        legacy_queue = transcode_root / QUEUE_NAME
        if not self.queue.exists() and not self.queue.is_symlink() and legacy_queue.is_file():
            if _copy_once(legacy_queue, self.queue, database=False):
                migrated.append("转码任务队列 (queue.json)")

        # 4. Copy resumable transcode checkpoints if present.
        legacy_ckpt = transcode_root / "checkpoints"
        if not self.checkpoints.exists() and legacy_ckpt.is_dir():
            staged = self.root / f".checkpoints-migrate-{uuid4().hex[:8]}"
            try:
                shutil.copytree(legacy_ckpt, staged)
                staged.rename(self.checkpoints)
                migrated.append("断点缓存 (checkpoints)")
            finally:
                if staged.exists():
                    shutil.rmtree(staged, ignore_errors=True)

        return migrated


def legacy_picmatch_root() -> Path:
    """Return PicMatch's per-user data directory."""
    return _platform_data_root(LEGACY_PICMATCH_DIR, linux_lower=True)


def legacy_transcode_root() -> Path:
    """Return VideoTranscode's per-user data directory."""
    return _platform_data_root(LEGACY_TRANSCODE_DIR, linux_lower=False)


def _load_merged_legacy_settings(
    transcode_settings: Path,
    picmatch_settings: Path,
) -> dict[str, object] | None:
    payload: dict[str, object] = {}
    found = False
    if transcode_settings.is_file():
        try:
            loaded = json.loads(transcode_settings.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            loaded = None
        if isinstance(loaded, dict):
            payload.update(loaded)
            found = True
    if picmatch_settings.is_file():
        try:
            loaded_pm = json.loads(picmatch_settings.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            loaded_pm = None
        if isinstance(loaded_pm, dict):
            payload["dedupe"] = loaded_pm
            found = True
    return payload if found else None


def _write_json_atomic(target: Path, value: dict[str, object]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=target.parent,
        prefix=".mediaslim-migrate-",
        delete=False,
    ) as stream:
        staged = Path(stream.name)
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        staged.replace(target)
    finally:
        staged.unlink(missing_ok=True)


def _backup_database(source: Path, target: Path) -> None:
    last_progress = time.monotonic()

    def check_progress(status: int, _left: int, _total: int) -> None:
        nonlocal last_progress
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            if time.monotonic() - last_progress > 5:
                raise sqlite3.OperationalError(
                    f"旧版数据库仍在使用，请关闭旧版 Picmatch：{source}"
                )
        else:
            last_progress = time.monotonic()

    with (
        closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as old,
        closing(sqlite3.connect(target)) as copy,
    ):
        tables = {
            row[0]
            for row in old.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if not {"images", "duplicate_groups", "group_items"} <= tables:
            raise sqlite3.DatabaseError(f"无法识别旧版 Picmatch 数据库：{source}")
        old.backup(copy, pages=256, progress=check_progress, sleep=0.05)
        if copy.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise sqlite3.DatabaseError(f"旧版数据库完整性检查失败：{source}")


def _copy_once(source: Path, target: Path, *, database: bool) -> bool:
    with NamedTemporaryFile(
        dir=target.parent, prefix=".mediaslim-migrate-", delete=False
    ) as stream:
        staged = Path(stream.name)
    try:
        if database:
            _backup_database(source, staged)
        else:
            shutil.copyfile(source, staged)
        with staged.open("rb+") as stream:
            os.fsync(stream.fileno())
        try:
            if os.name == "nt":
                staged.rename(target)
            else:
                os.link(staged, target)
        except FileExistsError:
            return False
        return True
    finally:
        staged.unlink(missing_ok=True)


class RunLog:
    """Own the unified file and console handlers for one application run."""

    def __init__(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.path = directory / f"MediaSlim-{timestamp}-{uuid4().hex[:8]}.log"
        self.logger = logging.getLogger("mediaslim")

        formatter = logging.Formatter(
            "%(asctime)s | %(levelname)s | %(name)s | %(threadName)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        self._file = RotatingFileHandler(
            self.path,
            maxBytes=_MAX_LOG_BYTES,
            backupCount=_BACKUP_COUNT,
            encoding="utf-8",
        )
        self._console = logging.StreamHandler()
        root = logging.getLogger()
        root.setLevel(logging.INFO)
        for handler in (self._file, self._console):
            handler.setFormatter(formatter)
            root.addHandler(handler)

    def export(self) -> Path:
        """Copy this run's active and rotated logs into a timestamped export folder."""
        self._file.acquire()
        try:
            self._file.flush()
            segments = [self.path]
            segments.extend(
                self.path.with_name(f"{self.path.name}.{index}")
                for index in range(1, _BACKUP_COUNT + 1)
            )
            snapshot = [
                (path.name, path.read_bytes()) for path in segments if path.is_file()
            ]
        finally:
            self._file.release()

        exports = self.path.parent / "exports"
        exports.mkdir(exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        target = Path(mkdtemp(prefix=f"MediaSlim-{stamp}-", dir=exports))
        try:
            for name, contents in snapshot:
                (target / name).write_bytes(contents)
        except OSError:
            try:
                shutil.rmtree(target)
            except OSError:
                self.logger.exception("Could not clean incomplete log export: %s", target)
            raise
        return target

    def close(self) -> None:
        root = logging.getLogger()
        for handler in (self._file, self._console):
            root.removeHandler(handler)
            handler.close()


@dataclass(slots=True)
class Runtime:
    """Open application resources shared across all workspaces."""

    paths: RuntimePaths
    db: object
    log: RunLog
    migrated: list[str]

    @classmethod
    def open(
        cls,
        paths: RuntimePaths,
        legacy_picmatch: Path | None = None,
        legacy_transcode: Path | None = None,
    ) -> Runtime:
        """Open persistent state and roll back startup resources on failure."""
        from mediaslim.db.database import Database

        log: RunLog | None = None
        db: Database | None = None
        try:
            with paths.prepare(legacy_picmatch, legacy_transcode) as migrated:
                log = RunLog(paths.logs)
                db = Database(paths.database)
        except Exception:
            if log is not None:
                log.logger.exception("Cannot open workspace: %s", paths.root)
                log.close()
            if db is not None:
                db.close()
            raise
        return cls(paths, db, log, migrated)

    def close(self) -> None:
        """Release database and log file handles after workers have stopped."""
        try:
            self.db.close()
        finally:
            self.log.close()


class StartupThread(QThread):
    """Run first-launch SQLite backup and workspace initialization off the GUI thread."""

    def __init__(
        self,
        paths: RuntimePaths,
        legacy_picmatch: Path | None = None,
        legacy_transcode: Path | None = None,
    ) -> None:
        super().__init__()
        self.paths = paths
        self.legacy_picmatch = legacy_picmatch
        self.legacy_transcode = legacy_transcode
        self.result: Runtime | None = None
        self.error: str | None = None

    def run(self) -> None:
        try:
            self.result = Runtime.open(
                self.paths, self.legacy_picmatch, self.legacy_transcode
            )
        except Exception as exc:
            logging.getLogger("mediaslim").exception("Workspace initialization failed")
            self.error = str(exc)


class LogExportThread(QThread):
    """Export the active run log without blocking navigation or task controls."""

    def __init__(self, log: RunLog) -> None:
        super().__init__()
        self.log = log
        self.result: Path | None = None
        self.error: str | None = None

    def run(self) -> None:
        try:
            self.result = self.log.export()
        except OSError as exc:
            self.log.logger.exception("Log export failed")
            self.error = str(exc)
