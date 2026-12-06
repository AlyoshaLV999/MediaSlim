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

    def close(self) -> None:
        with self._lock:
            self._conn.close()
