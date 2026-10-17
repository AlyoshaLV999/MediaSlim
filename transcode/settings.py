"""Stable per-user settings and run log locations."""
import json
import logging
import os
import shutil
from datetime import datetime
from pathlib import Path

APP_ID = "VideoTranscode"


def data_directory() -> Path:
    """Return a location that survives application upgrades."""
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return base / APP_ID


def load_settings() -> dict[str, object]:
    """Read settings; malformed data is reported to the caller."""
    path = data_directory() / "settings.json"
    if not path.exists():
        return {}
    with path.open(encoding="utf-8") as stream:
        value = json.load(stream)
    if not isinstance(value, dict):
        raise ValueError("配置文件应为 JSON 对象")
    return value


def save_settings(value: dict[str, object]) -> None:
    """Atomically replace settings to avoid partial writes."""
    path = data_directory() / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def setup_logging() -> Path:
    """Create this run's log in the stable user data directory."""
    log_dir = data_directory() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / f"run-{datetime.now():%Y%m%d-%H%M%S-%f}.log"
    logging.basicConfig(filename=path, encoding="utf-8", level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s", force=True)
    return path


def export_log(log_path: Path) -> Path:
    """Copy this run's log to a dated subfolder within the log directory."""
    for handler in logging.getLogger().handlers:
        handler.flush()
    target = log_path.parent / "exports" / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    target.mkdir(parents=True, exist_ok=False)
    return Path(shutil.copy2(log_path, target / log_path.name))
