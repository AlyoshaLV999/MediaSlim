"""Persistent fingerprint cache and transactional review snapshots."""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from collections.abc import Iterable, Iterator
from itertools import islice
from pathlib import Path
from typing import TypeVar

import numpy as np

from mediaslim.dedupe.filesystem import FileInfo
from mediaslim.dedupe.imaging import ALGO_VERSION, HISTOGRAM_BINS, THUMB_SIDE, Fingerprint
from mediaslim.dedupe.storage_io import drive_root_key, is_drive_online
from mediaslim.dedupe.video_fingerprint import (
    SAMPLE_COUNT as VIDEO_SAMPLE_COUNT,
    VIDEO_ALGO_VERSION,
    VIDEO_HIST_BINS,
    VIDEO_THUMB_SIDE,
    VideoFingerprint,
)

_CACHE_BATCH_SIZE = 400
_T = TypeVar("_T")

_IMAGES_SCHEMA = """
CREATE TABLE {table} (
    id INTEGER PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    file_size INTEGER NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    phash INTEGER NOT NULL,
    hist BLOB NOT NULL,
    mtime_ns INTEGER NOT NULL,
    algo_version INTEGER NOT NULL,
    file_hash TEXT,
    thumb64 BLOB
)
"""

_GROUPS_SCHEMA = """
CREATE TABLE {table} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""

_ITEMS_SCHEMA = """
CREATE TABLE IF NOT EXISTS group_items (
    group_id INTEGER NOT NULL REFERENCES duplicate_groups(id) ON DELETE CASCADE,
    image_id INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE,
    file_size INTEGER NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    mtime_ns INTEGER,
    PRIMARY KEY(group_id, image_id)
)
"""

_META_SCHEMA = """
CREATE TABLE IF NOT EXISTS app_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
)
"""

_VIDEOS_SCHEMA = """
CREATE TABLE IF NOT EXISTS videos (
    id INTEGER PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    file_size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    duration REAL NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    fps REAL NOT NULL,
    bitrate INTEGER NOT NULL,
    codec TEXT NOT NULL,
    frame_hashes BLOB NOT NULL,
    frame_valid BLOB NOT NULL,
    frame_thumbs BLOB NOT NULL,
    frame_hists BLOB NOT NULL,
    preview_jpg BLOB,
    algo_version INTEGER NOT NULL,
    file_hash TEXT
)
"""

_VIDEO_GROUPS_SCHEMA = """
CREATE TABLE IF NOT EXISTS video_duplicate_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""

_VIDEO_ITEMS_SCHEMA = """
CREATE TABLE IF NOT EXISTS video_group_items (
    group_id INTEGER NOT NULL REFERENCES video_duplicate_groups(id) ON DELETE CASCADE,
    video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
    file_size INTEGER NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    duration REAL NOT NULL,
    fps REAL NOT NULL,
    bitrate INTEGER NOT NULL,
    codec TEXT NOT NULL,
    mtime_ns INTEGER,
    PRIMARY KEY(group_id, video_id)
)
"""

_UPSERT_VIDEO = """
INSERT INTO videos(
    path, file_size, mtime_ns, duration, width, height, fps, bitrate, codec,
    frame_hashes, frame_valid, frame_thumbs, frame_hists, preview_jpg,
    algo_version, file_hash
)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(path) DO UPDATE SET
    file_size=excluded.file_size, mtime_ns=excluded.mtime_ns,
    duration=excluded.duration, width=excluded.width, height=excluded.height,
    fps=excluded.fps, bitrate=excluded.bitrate, codec=excluded.codec,
    frame_hashes=excluded.frame_hashes, frame_valid=excluded.frame_valid,
    frame_thumbs=excluded.frame_thumbs, frame_hists=excluded.frame_hists,
    preview_jpg=CASE WHEN length(excluded.preview_jpg) > 0 THEN excluded.preview_jpg ELSE videos.preview_jpg END,
    algo_version=excluded.algo_version,
    file_hash=excluded.file_hash
"""

_UPDATE_VIDEO_HASH = """
UPDATE videos
SET file_hash=?
WHERE path=? AND file_size=? AND mtime_ns=? AND algo_version=?
"""

_UPSERT_IMAGE = """
INSERT INTO images(
    path, file_size, width, height, phash, hist, mtime_ns,
    algo_version, file_hash, thumb64
)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(path) DO UPDATE SET
    file_size=excluded.file_size, width=excluded.width, height=excluded.height,
    phash=excluded.phash, hist=excluded.hist, mtime_ns=excluded.mtime_ns,
    algo_version=excluded.algo_version, file_hash=excluded.file_hash,
    thumb64=excluded.thumb64
"""


def _chunks(values: Iterable[_T]) -> Iterator[list[_T]]:
    iterator = iter(values)
    while batch := list(islice(iterator, _CACHE_BATCH_SIZE)):
        yield batch


class Database:
    """Serialize SQLite access across the UI and background workers."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA temp_store=MEMORY")
            self._conn.execute("PRAGMA cache_size=-32768")
            self._initialize()
        except (sqlite3.Error, OSError):
            self._conn.close()
            raise

    def _initialize(self) -> None:
        conn = self._conn
        conn.execute("PRAGMA foreign_keys=OFF")
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                image_columns = {
                    row["name"]: row["type"]
                    for row in conn.execute("PRAGMA table_info(images)")
                }
                if not image_columns:
                    conn.execute(_IMAGES_SCHEMA.format(table="images"))
                elif (
                    "algo_version" not in image_columns
                    or image_columns["hist"] != "BLOB"
                ):
                    conn.execute(_IMAGES_SCHEMA.format(table="images_migrating"))
                    conn.execute("""
                        INSERT INTO images_migrating(
                            id, path, file_size, width, height, phash, hist,
                            mtime_ns, algo_version
                        )
                        SELECT id, path, file_size, width, height, phash,
                               X'', 0, 0 FROM images
                    """)
                    conn.execute("DROP TABLE images")
                    conn.execute("ALTER TABLE images_migrating RENAME TO images")

                group_schema = conn.execute("""
                    SELECT sql FROM sqlite_master WHERE type='table' AND name='duplicate_groups'
                """).fetchone()
                if group_schema is None:
                    conn.execute(_GROUPS_SCHEMA.format(table="duplicate_groups"))
                elif "AUTOINCREMENT" not in group_schema["sql"].upper():
                    conn.execute(
                        _GROUPS_SCHEMA.format(table="duplicate_groups_migrating")
                    )
                    conn.execute("""
                        INSERT INTO duplicate_groups_migrating(id, created_at)
                        SELECT id, created_at FROM duplicate_groups
                    """)
                    conn.execute("DROP TABLE duplicate_groups")
                    conn.execute(
                        "ALTER TABLE duplicate_groups_migrating RENAME TO duplicate_groups"
                    )
                conn.execute(_ITEMS_SCHEMA)
                item_columns = {
                    row["name"]
                    for row in conn.execute("PRAGMA table_info(group_items)")
                }
                if "mtime_ns" not in item_columns:
                    conn.execute(
                        "ALTER TABLE group_items RENAME TO group_items_migrating"
                    )
                    conn.execute(_ITEMS_SCHEMA)
                    conn.execute("""
                        INSERT INTO group_items(group_id, image_id, file_size, width, height)
                        SELECT gi.group_id, i.id, i.file_size, i.width, i.height
                        FROM group_items_migrating gi LEFT JOIN images i ON i.id=gi.image_id
                    """)
                    conn.execute("DROP TABLE group_items_migrating")
                conn.execute("""
                    CREATE INDEX IF NOT EXISTS idx_group_items_image
                    ON group_items(image_id)
                """)
                conn.execute(_META_SCHEMA)
                conn.execute(_VIDEOS_SCHEMA)
                conn.execute(_VIDEO_GROUPS_SCHEMA)
                conn.execute(_VIDEO_ITEMS_SCHEMA)
                conn.execute("""
                    CREATE INDEX IF NOT EXISTS idx_video_group_items_video
                    ON video_group_items(video_id)
                """)
                if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise sqlite3.IntegrityError("审核数据库存在无效的图像引用")
        finally:
            conn.execute("PRAGMA foreign_keys=ON")

    def load_fingerprints(self, files: Iterable[FileInfo]) -> dict[str, Fingerprint]:
        """Reuse only current, correctly sized fingerprints for the discovered paths."""
        result: dict[str, Fingerprint] = {}
        with self._lock:
            for batch in _chunks(files):
                expected = {item.path: item for item in batch}
                params = ",".join("?" for _ in expected)
                for row in self._conn.execute(
                    f"SELECT * FROM images WHERE algo_version=? AND path IN ({params})",
                    (ALGO_VERSION, *expected),
                ):
                    item = expected[row["path"]]
                    if (row["file_size"], row["mtime_ns"]) != (
                        item.file_size,
                        item.mtime_ns,
                    ):
                        continue
                    hist, thumb = row["hist"], row["thumb64"]
                    if (
                        not isinstance(hist, bytes)
                        or len(hist) != HISTOGRAM_BINS * 4
                        or not isinstance(thumb, bytes)
                        or len(thumb) != THUMB_SIDE**2
                        or row["width"] <= 0
                        or row["height"] <= 0
                    ):
                        continue
                    vector = np.frombuffer(hist, dtype="<f4")
                    if not np.isfinite(vector).all():
                        continue
                    result[item.path] = Fingerprint(
                        item.path,
                        item.file_size,
                        row["width"],
                        row["height"],
                        row["phash"],
                        vector,
                        item.mtime_ns,
                        thumb,
                        row["file_hash"],
                    )
        return result

    def save_fingerprints(self, fingerprints: Iterable[Fingerprint]) -> None:
        """Write features without changing the snapshots already awaiting review."""
        rows = (
            (
                fp.path,
                fp.file_size,
                fp.width,
                fp.height,
                fp.phash,
                fp.hist.astype("<f4", copy=False).tobytes(),
                fp.mtime_ns,
                ALGO_VERSION,
                fp.file_hash,
                fp.thumb64,
            )
            for fp in fingerprints
        )
        with self._lock, self._conn:
            self._conn.executemany(_UPSERT_IMAGE, rows)

    def replace_groups(
        self,
        groups: Iterable[Iterable[Fingerprint]],
        stop: threading.Event,
    ) -> bool:
        """Publish one scan atomically. A cancellation rolls back all review edits."""
        with self._lock, self._conn:
            if stop.is_set():
                return False
            conn = self._conn
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM group_items")
            conn.execute("DELETE FROM duplicate_groups")
            for group in groups:
                if stop.is_set():
                    conn.rollback()
                    return False
                cur = conn.execute("INSERT INTO duplicate_groups DEFAULT VALUES")
                group_id = cur.lastrowid
                count = 0
                for fp in group:
                    if stop.is_set():
                        conn.rollback()
                        return False
                    item = conn.execute(
                        """
                        INSERT INTO group_items(group_id, image_id, file_size, width, height, mtime_ns)
                        SELECT ?, id, ?, ?, ?, ? FROM images
                        WHERE path=? AND file_size=? AND mtime_ns=? AND algo_version=?
                    """,
                        (
                            group_id,
                            fp.file_size,
                            fp.width,
                            fp.height,
                            fp.mtime_ns,
                            fp.path,
                            fp.file_size,
                            fp.mtime_ns,
                            ALGO_VERSION,
                        ),
                    )
                    if item.rowcount != 1:
                        raise sqlite3.IntegrityError(f"图像索引已变化: {fp.path}")
                    count += 1
                if count < 2:
                    raise ValueError("审核组至少需要两张图像")
            if stop.is_set():
                conn.rollback()
                return False
        return True

    def prune_missing(
        self,
        folders: Iterable[str],
        recursive: bool,
        discovered: set[str],
        logger: logging.Logger,
        stop: threading.Event,
    ) -> None:
        """Prune confirmed missing cache entries in this scan's directory scope."""
        removable: list[tuple[int, str, int]] = []
        lookup = os.path.normcase
        roots = {lookup(os.path.realpath(folder)) for folder in folders}
        prefixes = tuple(root.rstrip(os.sep) + os.sep for root in roots)
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, path, mtime_ns FROM images"
            ).fetchall()
        for row in rows:
            if stop.is_set():
                return
            path = row["path"]
            if path in discovered:
                continue
            directory = lookup(os.path.dirname(path))
            if directory not in roots and (
                not recursive or not directory.startswith(prefixes)
            ):
                continue
            try:
                os.lstat(path)
            except FileNotFoundError:
                removable.append((row["id"], path, row["mtime_ns"]))
            except OSError as exc:
                logger.warning("Orphan cache check failed: %s | %s", path, exc)
        if removable:
            with self._lock, self._conn:
                self._conn.executemany(
                    """
                    DELETE FROM images WHERE id=? AND path=? AND mtime_ns=?
                    AND NOT EXISTS (SELECT 1 FROM group_items WHERE image_id=images.id)
                """,
                    removable,
                )

    def list_groups(self) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute("""
                SELECT g.id, COUNT(gi.image_id) AS item_count
                FROM duplicate_groups g
                JOIN group_items gi ON gi.group_id=g.id
                GROUP BY g.id ORDER BY g.id
            """).fetchall()

    def get_group(self, group_id: int) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(
                """
                SELECT i.id, i.path, gi.file_size, gi.width, gi.height,
                       i.phash, i.hist, gi.mtime_ns
                FROM group_items gi JOIN images i ON i.id=gi.image_id
                WHERE gi.group_id=?
                ORDER BY gi.file_size DESC, i.path
            """,
                (group_id,),
            ).fetchall()

    def remove_group(self, group_id: int) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM duplicate_groups WHERE id=?", (group_id,))

    def group_count(self) -> int:
        with self._lock:
            return int(
                self._conn.execute("SELECT COUNT(*) FROM duplicate_groups").fetchone()[0]
            )

    def image_count_in_groups(self) -> int:
        with self._lock:
            return int(
                self._conn.execute("SELECT COUNT(*) FROM group_items").fetchone()[0]
            )

    def image_cache_count(self) -> int:
        """Return total cached image fingerprint records."""
        with self._lock:
            return int(
                self._conn.execute("SELECT COUNT(*) FROM images").fetchone()[0]
            )

    def load_video_fingerprints(
        self,
        files: Iterable[FileInfo],
        *,
        include_preview: bool = True,
    ) -> dict[str, VideoFingerprint]:
        """Reuse cached video fingerprints matching path, size, mtime, and algo version."""
        result: dict[str, VideoFingerprint] = {}
        expected_hashes_bytes = VIDEO_SAMPLE_COUNT * 8
        expected_thumbs_bytes = VIDEO_SAMPLE_COUNT * (VIDEO_THUMB_SIDE**2)
        expected_hists_bytes = VIDEO_SAMPLE_COUNT * VIDEO_HIST_BINS * 4
        columns = (
            "path, file_size, mtime_ns, duration, width, height, fps, bitrate, codec, "
            "frame_hashes, frame_valid, frame_thumbs, frame_hists, preview_jpg, file_hash"
            if include_preview
            else "path, file_size, mtime_ns, duration, width, height, fps, bitrate, codec, "
            "frame_hashes, frame_valid, frame_thumbs, frame_hists, file_hash"
        )
        with self._lock:
            for batch in _chunks(files):
                expected = {item.path: item for item in batch}
                params = ",".join("?" for _ in expected)
                for row in self._conn.execute(
                    f"SELECT {columns} FROM videos WHERE algo_version=? AND path IN ({params})",
                    (VIDEO_ALGO_VERSION, *expected),
                ):
                    item = expected[row["path"]]
                    if (row["file_size"], row["mtime_ns"]) != (item.file_size, item.mtime_ns):
                        continue
                    fhashes = row["frame_hashes"]
                    fvalid = row["frame_valid"]
                    fthumbs = row["frame_thumbs"]
                    fhists = row["frame_hists"]
                    if (
                        not isinstance(fhashes, bytes)
                        or len(fhashes) != expected_hashes_bytes
                        or not isinstance(fvalid, bytes)
                        or len(fvalid) != VIDEO_SAMPLE_COUNT
                        or not isinstance(fthumbs, bytes)
                        or len(fthumbs) != expected_thumbs_bytes
                        or not isinstance(fhists, bytes)
                        or len(fhists) != expected_hists_bytes
                        or row["width"] <= 0
                        or row["height"] <= 0
                        or row["duration"] <= 0
                    ):
                        continue
                    hashes_arr = np.frombuffer(fhashes, dtype="<i8")
                    thumbs_arr = np.frombuffer(fthumbs, dtype=np.uint8).reshape(
                        VIDEO_SAMPLE_COUNT, VIDEO_THUMB_SIDE, VIDEO_THUMB_SIDE
                    ).copy()
                    hists_arr = np.frombuffer(fhists, dtype="<f4").reshape(
                        VIDEO_SAMPLE_COUNT, VIDEO_HIST_BINS
                    ).copy()
                    if not np.isfinite(hists_arr).all():
                        continue
                    preview = bytes(row["preview_jpg"] or b"") if include_preview else b""
                    result[item.path] = VideoFingerprint(
                        path=item.path,
                        file_size=item.file_size,
                        mtime_ns=item.mtime_ns,
                        duration=float(row["duration"]),
                        width=int(row["width"]),
                        height=int(row["height"]),
                        fps=float(row["fps"]),
                        bitrate=int(row["bitrate"]),
                        codec=str(row["codec"]),
                        frame_hashes=tuple(int(v) for v in hashes_arr),
                        frame_valid=bytes(fvalid),
                        frame_thumbs=thumbs_arr,
                        frame_hists=hists_arr,
                        preview_jpg=preview,
                        file_hash=row["file_hash"],
                    )
        return result

    def save_video_fingerprints(self, fingerprints: Iterable[VideoFingerprint]) -> None:
        """Persist video features without touching pending video review groups."""
        rows = (
            (
                fp.path,
                fp.file_size,
                fp.mtime_ns,
                fp.duration,
                fp.width,
                fp.height,
                fp.fps,
                fp.bitrate,
                fp.codec,
                np.asarray(fp.frame_hashes, dtype="<i8").tobytes(),
                fp.frame_valid,
                np.asarray(fp.frame_thumbs, dtype=np.uint8).tobytes(),
                np.asarray(fp.frame_hists, dtype="<f4").tobytes(),
                fp.preview_jpg,
                VIDEO_ALGO_VERSION,
                fp.file_hash,
            )
            for fp in fingerprints
        )
        with self._lock, self._conn:
            self._conn.executemany(_UPSERT_VIDEO, rows)

    def update_video_file_hashes(
        self, updates: Iterable[tuple[str, int, int, str]]
    ) -> None:
        """Update only ``file_hash`` on existing cached video rows without rewriting BLOBs."""
        rows = [
            (file_hash, path, file_size, mtime_ns, VIDEO_ALGO_VERSION)
            for path, file_size, mtime_ns, file_hash in updates
        ]
        if not rows:
            return
        with self._lock, self._conn:
            self._conn.executemany(_UPDATE_VIDEO_HASH, rows)

    def replace_video_groups(
        self,
        groups: Iterable[Iterable[VideoFingerprint]],
        stop: threading.Event,
    ) -> bool:
        """Publish duplicate video groups atomically; cancellation rolls back."""
        with self._lock, self._conn:
            if stop.is_set():
                return False
            conn = self._conn
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM video_group_items")
            conn.execute("DELETE FROM video_duplicate_groups")
            for group in groups:
                if stop.is_set():
                    conn.rollback()
                    return False
                cur = conn.execute("INSERT INTO video_duplicate_groups DEFAULT VALUES")
                group_id = cur.lastrowid
                count = 0
                for fp in group:
                    if stop.is_set():
                        conn.rollback()
                        return False
                    item = conn.execute(
                        """
                        INSERT INTO video_group_items(
                            group_id, video_id, file_size, width, height,
                            duration, fps, bitrate, codec, mtime_ns
                        )
                        SELECT ?, id, ?, ?, ?, ?, ?, ?, ?, ? FROM videos
                        WHERE path=? AND file_size=? AND mtime_ns=? AND algo_version=?
                        """,
                        (
                            group_id,
                            fp.file_size,
                            fp.width,
                            fp.height,
                            fp.duration,
                            fp.fps,
                            fp.bitrate,
                            fp.codec,
                            fp.mtime_ns,
                            fp.path,
                            fp.file_size,
                            fp.mtime_ns,
                            VIDEO_ALGO_VERSION,
                        ),
                    )
                    if item.rowcount != 1:
                        raise sqlite3.IntegrityError(f"视频索引已变化: {fp.path}")
                    count += 1
                if count < 2:
                    raise ValueError("视频去重组至少需要两条视频")
            if stop.is_set():
                conn.rollback()
                return False
        return True

    def prune_missing_videos(
        self,
        folders: Iterable[str],
        recursive: bool,
        discovered: set[str],
        logger: logging.Logger,
        stop: threading.Event,
    ) -> None:
        """Prune confirmed missing video cache entries within the scanned scope."""
        removable: list[tuple[int, str, int]] = []
        lookup = os.path.normcase
        roots = {lookup(os.path.realpath(folder)) for folder in folders}
        prefixes = tuple(root.rstrip(os.sep) + os.sep for root in roots)
        with self._lock:
            rows = self._conn.execute("SELECT id, path, mtime_ns FROM videos").fetchall()
        online_drives: dict[str, bool] = {}
        for row in rows:
            if stop.is_set():
                return
            path = row["path"]
            if path in discovered:
                continue
            directory = lookup(os.path.dirname(path))
            if directory not in roots and (
                not recursive or not directory.startswith(prefixes)
            ):
                continue
            drive_root = drive_root_key(path)
            online = online_drives.get(drive_root)
            if online is None:
                online = is_drive_online(drive_root)
                online_drives[drive_root] = online
                if not online:
                    logger.warning(
                        "Skipping orphan video cache cleanup for offline drive: %s",
                        drive_root,
                    )
            if not online:
                continue
            try:
                os.lstat(path)
            except FileNotFoundError:
                removable.append((row["id"], path, row["mtime_ns"]))
            except OSError as exc:
                logger.warning("Orphan video cache check failed: %s | %s", path, exc)
        if removable:
            with self._lock, self._conn:
                self._conn.executemany(
                    """
                    DELETE FROM videos WHERE id=? AND path=? AND mtime_ns=?
                    AND NOT EXISTS (SELECT 1 FROM video_group_items WHERE video_id=videos.id)
                    """,
                    removable,
                )

    def list_video_groups(self) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute("""
                SELECT g.id, COUNT(vi.video_id) AS item_count
                FROM video_duplicate_groups g
                JOIN video_group_items vi ON vi.group_id=g.id
                GROUP BY g.id ORDER BY g.id
            """).fetchall()

    def get_video_group(self, group_id: int) -> list[sqlite3.Row]:
        """Return group members ordered from highest clarity to lowest."""
        with self._lock:
            return self._conn.execute(
                """
                SELECT v.id, v.path, vi.file_size, vi.width, vi.height,
                       vi.duration, vi.fps, vi.bitrate, vi.codec,
                       vi.mtime_ns, v.preview_jpg
                FROM video_group_items vi JOIN videos v ON v.id=vi.video_id
                WHERE vi.group_id=?
                ORDER BY (vi.width * vi.height) DESC, ROUND(vi.fps) DESC,
                         vi.bitrate DESC, vi.file_size DESC, v.path ASC
                """,
                (group_id,),
            ).fetchall()

    def remove_video_group(self, group_id: int) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM video_duplicate_groups WHERE id=?", (group_id,))

    def video_group_count(self) -> int:
        with self._lock:
            return int(
                self._conn.execute("SELECT COUNT(*) FROM video_duplicate_groups").fetchone()[0]
            )

    def video_count_in_groups(self) -> int:
        with self._lock:
            return int(
                self._conn.execute("SELECT COUNT(*) FROM video_group_items").fetchone()[0]
            )

    def video_cache_count(self) -> int:
        """Return total cached video fingerprint records."""
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0])

    def video_reclaimable_bytes(self, keep_lowest: bool = False) -> int:
        """Estimate reclaimable bytes for the selected automatic keep strategy."""
        total = 0
        with self._lock:
            for grp in self.list_video_groups():
                rows = self.get_video_group(int(grp["id"]))
                if len(rows) > 1:
                    victims = rows[:-1] if keep_lowest else rows[1:]
                    total += sum(int(r["file_size"]) for r in victims)
        return total

    def close(self) -> None:
        with self._lock:
            self._conn.close()
