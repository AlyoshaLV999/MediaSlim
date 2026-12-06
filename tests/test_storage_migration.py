"""Verify zero-loss automatic migration from PicMatch and VideoTranscode."""

import json
import sqlite3

from mediaslim.db.database import Database
from mediaslim.storage import Runtime, RuntimePaths


def _create_legacy_picmatch_db(path):
    db = Database(path)
    try:
        conn = db._conn
        with conn:
            conn.execute(
                "INSERT INTO images (id, path, file_size, width, height, phash, hist, mtime_ns, algo_version) "
                "VALUES (1, 'C:/img/a.jpg', 1000, 100, 100, 12, X'00', 111, 2)"
            )
            conn.execute(
                "INSERT INTO images (id, path, file_size, width, height, phash, hist, mtime_ns, algo_version) "
                "VALUES (2, 'C:/img/b.jpg', 900, 100, 100, 12, X'00', 222, 2)"
            )
            conn.execute("INSERT INTO duplicate_groups (id) VALUES (7)")
            conn.execute(
                "INSERT INTO group_items (group_id, image_id, file_size, width, height, mtime_ns) "
                "VALUES (7, 1, 1000, 100, 100, 111), (7, 2, 900, 100, 100, 222)"
            )
    finally:
        db.close()


def test_zero_loss_migration_and_idempotency(tmp_path):
    legacy_pm = tmp_path / "Picmatch"
    legacy_vt = tmp_path / "VideoTranscode"
    target_root = tmp_path / "MediaSlim"
    legacy_pm.mkdir()
    legacy_vt.mkdir()

    _create_legacy_picmatch_db(legacy_pm / "data.db")
    (legacy_pm / "picmatch_settings.json").write_text(
        json.dumps({"move_to_recycle_bin": False, "candidate_phash_distance": 10}),
        encoding="utf-8",
    )
    (legacy_vt / "settings.json").write_text(
        json.dumps({"codec": "av1", "crf": 30}),
        encoding="utf-8",
    )
    (legacy_vt / "queue.json").write_text(
        json.dumps({"version": 1, "video": [{"identifier": "abc"}], "audio": [], "image": []}),
        encoding="utf-8",
    )
    ckpt = legacy_vt / "checkpoints" / "video" / "abc"
    ckpt.mkdir(parents=True)
    (ckpt / "progress.json").write_text('{"seconds": 12.5}', encoding="utf-8")

    paths = RuntimePaths(target_root)
    runtime = Runtime.open(paths, legacy_picmatch=legacy_pm, legacy_transcode=legacy_vt)
    try:
        assert len(runtime.migrated) == 4
        assert runtime.db.image_cache_count() == 2
        assert runtime.db.group_count() == 1
        assert runtime.db.image_count_in_groups() == 2
        rows = runtime.db.get_group(7)
        assert [r["path"] for r in rows] == ["C:/img/a.jpg", "C:/img/b.jpg"]
    finally:
        runtime.close()

    # Legacy data remains untouched.
    assert (legacy_pm / "data.db").is_file()
    assert (legacy_vt / "settings.json").is_file()

    # Merged settings and copied queue/checkpoints exist.
    merged = json.loads(paths.settings.read_text(encoding="utf-8"))
    assert merged["codec"] == "av1"
    assert merged["dedupe"]["move_to_recycle_bin"] is False
    assert (paths.checkpoints / "video" / "abc" / "progress.json").is_file()

    # Second startup is idempotent and does not re-migrate or overwrite user edits.
    merged["codec"] = "h265"
    paths.settings.write_text(json.dumps(merged), encoding="utf-8")
    runtime2 = Runtime.open(paths, legacy_picmatch=legacy_pm, legacy_transcode=legacy_vt)
    try:
        assert runtime2.migrated == []
        assert runtime2.db.image_cache_count() == 2
    finally:
        runtime2.close()
    assert json.loads(paths.settings.read_text(encoding="utf-8"))["codec"] == "h265"


def test_never_overwrites_existing_mediaslim_database(tmp_path):
    legacy_pm = tmp_path / "Picmatch"
    legacy_vt = tmp_path / "VideoTranscode"
    target_root = tmp_path / "MediaSlim"
    legacy_pm.mkdir()
    legacy_vt.mkdir()
    target_root.mkdir()

    _create_legacy_picmatch_db(legacy_pm / "data.db")
    # Pre-existing empty MediaSlim database must not be clobbered.
    existing = Database(target_root / "data.db")
    existing.close()

    runtime = Runtime.open(RuntimePaths(target_root), legacy_picmatch=legacy_pm, legacy_transcode=legacy_vt)
    try:
        assert runtime.db.image_cache_count() == 0
        assert "data.db" not in " ".join(runtime.migrated)
    finally:
        runtime.close()
