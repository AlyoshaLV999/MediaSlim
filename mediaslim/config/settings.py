"""Stable per-user settings and run log helpers."""

from __future__ import annotations

import json
import logging
import os
import shutil
from datetime import datetime
from pathlib import Path

from mediaslim.storage import APP_ID, RuntimePaths

__all__ = [
    "APP_ID",
    "data_directory",
    "load_settings",
    "save_settings",
    "setup_logging",
    "export_log",
]


def data_directory() -> Path:
    """Return the unified per-user application data directory."""
    return RuntimePaths.for_current_user().root


def load_settings(path: Path | None = None) -> dict[str, object]:
    """Read settings; malformed data is reported to the caller."""
    target = path or (data_directory() / "settings.json")
    if not target.exists():
        return {}
    with target.open(encoding="utf-8") as stream:
        value = json.load(stream)
    if not isinstance(value, dict):
        raise ValueError("配置文件应为 JSON 对象")
    return value


def save_settings(value: dict[str, object], path: Path | None = None) -> None:
    """Atomically replace settings to avoid partial writes."""
    target = path or (data_directory() / "settings.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".json.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def setup_logging() -> Path:
    """Create a standalone run log in the unified user data directory."""
    log_dir = data_directory() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / f"MediaSlim-{datetime.now():%Y%m%d-%H%M%S-%f}.log"
    logging.basicConfig(
        filename=path,
        encoding="utf-8",
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(threadName)s | %(message)s",
        force=True,
    )
    return path


def export_log(log_path: Path) -> Path:
    """Copy a standalone run log to a dated subfolder within the log directory."""
    for handler in logging.getLogger().handlers:
        handler.flush()
    target = log_path.parent / "exports" / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    target.mkdir(parents=True, exist_ok=False)
    return Path(shutil.copy2(log_path, target / log_path.name))
