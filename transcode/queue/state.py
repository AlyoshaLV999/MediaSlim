"""Atomic storage for the desktop queues; no Qt objects or worker state are persisted."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, fields, is_dataclass
from pathlib import Path
from typing import Any

from transcode.config.settings import data_directory


def _json_value(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if is_dataclass(value) and not isinstance(value, type):
        return {key: _json_value(item) for key, item in asdict(value).items()}
    if isinstance(value, (tuple, list)):
        return [_json_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    return value


def save_queue(video: list[dict], audio: list[dict], image: list[dict] | None = None) -> None:
    """Replace the previous queues atomically after flushing the new snapshot."""
    path = data_directory() / "queue.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump({"version": 1, "video": _json_value(video),
                       "audio": _json_value(audio), "image": _json_value(image or [])}, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def load_queue(include_images: bool = False) -> tuple[list[dict], list[dict]] | tuple[list[dict], list[dict], list[dict]]:
    """Read saved queues; the default two-queue return keeps older callers compatible."""
    path = data_directory() / "queue.json"
    if not path.exists():
        return ([], [], []) if include_images else ([], [])
    with path.open(encoding="utf-8") as stream:
        saved = json.load(stream)
    if (not isinstance(saved, dict) or type(saved.get("version")) is not int
            or saved["version"] != 1
            or not isinstance(saved.get("video"), list)
            or not isinstance(saved.get("audio"), list)
            or not isinstance(saved.get("image", []), list)):
        raise ValueError("队列文件格式无效")
    return (saved["video"], saved["audio"], saved.get("image", [])) if include_images else (
        saved["video"], saved["audio"])


def media_fields(record: object, media_type: type) -> dict:
    """Filter optional probe metadata so damaged files cannot break queue painting."""
    if not isinstance(record, dict):
        return {}
    result = {}
    for field in fields(media_type):
        value = record.get(field.name)
        if value is None:
            continue
        if field.name in {"codec"} and isinstance(value, str):
            result[field.name] = value
        elif field.name == "bitrate_is_total" and isinstance(value, bool):
            result[field.name] = value
        elif field.name not in {"codec", "bitrate_is_total"} and isinstance(value, (int, float)) and not isinstance(value, bool):
            result[field.name] = value
    return result


def saved_result(record: object) -> dict | None:
    """Restore only known path fields to Path for existing output and archive UI."""
    if not isinstance(record, dict) or not isinstance(record.get("status"), str):
        return None
    result = dict(record)
    for field in ("input", "output", "archived_to"):
        value = result.get(field)
        result[field] = Path(value) if isinstance(value, str) and value else None
    identity = result.get("source_identity")
    if isinstance(identity, list) and len(identity) == 4 and all(type(part) is int for part in identity):
        result["source_identity"] = tuple(identity)
    return result
