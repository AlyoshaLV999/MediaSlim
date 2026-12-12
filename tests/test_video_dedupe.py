"""End-to-end tests for multi-frame video deduplication and clarity ranking."""

from __future__ import annotations

import errno
import logging
import shutil
import subprocess
import threading
from dataclasses import replace
from pathlib import Path

import cv2
import numpy as np
import pytest
from PySide6.QtWidgets import QApplication

from mediaslim.db.database import Database
from mediaslim.dedupe import storage_io, video_fingerprint, video_scanner
from mediaslim.dedupe.filesystem import FileInfo
from mediaslim.dedupe.storage_io import DriveDisconnectedError, DriveGuard
from mediaslim.dedupe.video_config import VideoDedupeSettings
from mediaslim.dedupe.video_deletion import auto_deduplicate_videos
from mediaslim.dedupe.video_fingerprint import (
    SAMPLE_COUNT,
    VIDEO_HIST_BINS,
    VIDEO_THUMB_SIDE,
    VideoFingerprint,
    compare_video_fingerprints,
)
from mediaslim.dedupe.video_scanner import VideoScanner, _find_video_candidates
from mediaslim.ui.video_dedupe_settings_dialog import VideoDedupeSettingsDialog


def _make_video(
    filter_src: str,
    dest: Path,
    width: int,
    height: int,
    crf: int = 23,
    duration: int = 4,
) -> None:
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            filter_src,
            "-t",
            str(duration),
            "-vf",
            f"scale={width}:{height},format=yuv420p",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            str(crf),
            str(dest),
        ],
        check=True,
    )


def test_video_dedupe_groups_multires_keeps_highest_clarity(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe not available")

    folder = tmp_path / "videos"
    folder.mkdir()

    high = folder / "scene_720p.mp4"
    low = folder / "scene_360p.mp4"
    low_copy = folder / "scene_360p_copy.mp4"
    other = folder / "other_scene.mp4"

    _make_video("testsrc2=size=1280x720:rate=24:duration=4", high, 1280, 720, crf=18)
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(high),
            "-vf",
            "scale=640:360",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "32",
            str(low),
        ],
        check=True,
    )
    shutil.copyfile(low, low_copy)
    other_trimmed = folder / "other_4s.mp4"
    _make_video("cellauto=size=1280x720:rate=24:full=0:rule=110", other_trimmed, 1280, 720, crf=23)

    db = Database(tmp_path / "test.db")
    try:
        settings = VideoDedupeSettings.default_for_machine()
        scanner = VideoScanner(db, settings, logging.getLogger("test_video_dedupe"))
        result = scanner.run([str(folder)])

        assert not result.cancelled
        assert result.images == 4
        assert result.duplicate_groups == 1
        assert db.video_cache_count() == 4

        groups = db.list_video_groups()
        assert len(groups) == 1
        rows = db.get_video_group(int(groups[0]["id"]))
        assert len(rows) == 3
        assert Path(rows[0]["path"]) == high
        assert {Path(r["path"]) for r in rows} == {high, low, low_copy}
        assert all(bytes(r["preview_jpg"]) for r in rows)

        # Second scan hits SQLite cache cleanly with identical result.
        result2 = scanner.run([str(folder)])
        assert result2.duplicate_groups == 1
        assert db.video_cache_count() == 4

        # Lean cache load + hash update must preserve existing preview_jpg BLOBs.
        files = [
            FileInfo(str(p), p.stat().st_size, p.stat().st_mtime_ns)
            for p in (high, low, low_copy, other_trimmed)
        ]
        lean = db.load_video_fingerprints(files, include_preview=False)
        assert len(lean) == 4
        assert all(fp.preview_jpg == b"" for fp in lean.values())
        db.update_video_file_hashes(
            [(str(high), files[0].file_size, files[0].mtime_ns, "deadbeef")]
        )
        full_after = db.load_video_fingerprints([files[0]], include_preview=True)
        assert full_after[str(high)].file_hash == "deadbeef"
        assert full_after[str(high)].preview_jpg

        stats = auto_deduplicate_videos(db, recycle=False, logger=logging.getLogger("test_video_dedupe"))
        assert stats.errors == 0
        assert stats.count == 2
        assert high.is_file()
        assert other_trimmed.is_file()
        assert not low.exists()
        assert not low_copy.exists()
        assert db.video_group_count() == 0
    finally:
        db.close()


def _synthetic_fp(
    name: str,
    duration: float,
    width: int,
    height: int,
    hashes: tuple[int, ...],
    valid: bytes | None = None,
    thumb_val: int = 120,
) -> VideoFingerprint:
    thumbs = np.full(
        (SAMPLE_COUNT, VIDEO_THUMB_SIDE, VIDEO_THUMB_SIDE), thumb_val, dtype=np.uint8
    )
    hists = np.zeros((SAMPLE_COUNT, VIDEO_HIST_BINS), dtype=np.float32)
    hists[:, 0] = 1.0
    return VideoFingerprint(
        path=name,
        file_size=1000,
        mtime_ns=1,
        duration=duration,
        width=width,
        height=height,
        fps=30.0,
        bitrate=1000,
        codec="h264",
        frame_hashes=hashes,
        frame_valid=valid or (b"\x02" * SAMPLE_COUNT),
        frame_thumbs=thumbs,
        frame_hists=hists,
    )


def test_vectorized_candidates_match_brute_force_and_long_video_multiseek(tmp_path):
    settings = VideoDedupeSettings.default_for_machine()
    base_hashes = (11, 22, 33, 44, 55, 66, 77, 88)
    shifted_hashes = (999999, 11, 22, 33, 44, 55, 66, 77)  # matches at delta=+1
    near_hashes = tuple(h ^ 0b111 for h in base_hashes)  # hamming dist=3
    diff_hashes = tuple(~h for h in base_hashes)

    fps = [
        _synthetic_fp("a.mp4", 10.0, 1080, 1920, base_hashes),
        _synthetic_fp("b_shift.mp4", 10.2, 720, 1280, shifted_hashes),
        _synthetic_fp("c_near.mp4", 9.8, 1080, 1920, near_hashes),
        _synthetic_fp("d_low_contrast.mp4", 10.1, 1080, 1920, base_hashes, b"\x01\x01\x02\x02\x02\x02\x02\x02"),
        _synthetic_fp("e_diff.mp4", 10.0, 1080, 1920, diff_hashes),
        _synthetic_fp("f_ar.mp4", 10.0, 1920, 1080, base_hashes),
    ]
    fps.sort(key=lambda item: item.duration)

    candidates = _find_video_candidates(fps, settings, threading.Event())
    cand_set = {tuple(sorted(pair)) for pair in candidates}

    fast_matches: set[tuple[int, int]] = set()
    for i, j in candidates:
        if compare_video_fingerprints(fps[i], fps[j], settings, early_exit=True).same:
            fast_matches.add((min(i, j), max(i, j)))

    brute_matches: set[tuple[int, int]] = set()
    for i in range(len(fps)):
        for j in range(i + 1, len(fps)):
            if compare_video_fingerprints(fps[i], fps[j], settings, early_exit=False).same:
                brute_matches.add((i, j))

    assert brute_matches
    assert brute_matches <= cand_set
    assert fast_matches == brute_matches

    if shutil.which("ffmpeg") and shutil.which("ffprobe"):
        long_a = tmp_path / "long_a.mp4"
        long_b = tmp_path / "long_b.mp4"
        _make_video(
            "testsrc2=size=320x240:rate=10:duration=34",
            long_a,
            320,
            240,
            crf=24,
            duration=34,
        )
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(long_a),
                "-vf",
                "scale=160:120",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-crf",
                "30",
                str(long_b),
            ],
            check=True,
        )
        fp_a = video_fingerprint.fingerprint_video(long_a)
        fp_b = video_fingerprint.fingerprint_video(long_b)
        assert fp_a.duration > 30.0
        assert sum(1 for v in fp_a.frame_valid if v >= 1) >= 6
        assert compare_video_fingerprints(fp_a, fp_b, settings, early_exit=True).same


def test_hdd_sequential_prefetch_and_disconnect_recovery(tmp_path, monkeypatch):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe not available")

    folder = tmp_path / "hdd_videos"
    folder.mkdir()
    v1 = folder / "v1_720p.mp4"
    v2 = folder / "v2_360p.mp4"
    _make_video("testsrc2=size=640x360:rate=24:duration=4", v1, 640, 360, crf=20)
    shutil.copyfile(v1, v2)

    db = Database(tmp_path / "hdd.db")
    try:
        settings = replace(
            VideoDedupeSettings.default_for_machine(),
            io_mode="hdd",
            prefetch_buffer_mb=32,
            disconnect_wait_seconds=5,
            fingerprint_workers=2,
        )
        scanner = VideoScanner(db, settings, logging.getLogger("test_hdd"))
        res = scanner.run([str(folder)])
        assert not res.cancelled
        assert res.duplicate_groups == 1
    finally:
        db.close()

    # Now verify disconnect detection -> flush -> wait -> reconnect -> retry succeeds.
    flushed = []
    statuses = []
    online_checks = {"count": 0}
    stop_event = threading.Event()

    def fake_online(_root: str) -> bool:
        online_checks["count"] += 1
        return online_checks["count"] >= 3

    monkeypatch.setattr(storage_io, "is_drive_online", fake_online)
    guard = DriveGuard(
        [str(folder)],
        timeout_seconds=2,
        stop_event=stop_event,
        logger=logging.getLogger("test_guard"),
        on_flush=lambda: flushed.append(True),
        on_status=statuses.append,
        poll_interval=0.05,
        stabilize_seconds=0.05,
    )
    err = OSError(errno.EINVAL, "Invalid argument")
    assert guard.handle_disconnect(str(v1), err) is True
    assert flushed == [True]
    assert any("断开连接" in s for s in statuses)
    assert guard.pacing_delay(str(v1)) > 0.0

    # Timeout raises DriveDisconnectedError, preserves cached DB rows, and skips prune.
    db2 = Database(tmp_path / "offline.db")
    try:
        cached_fp = _synthetic_fp(str(v1), 4.0, 640, 360, (1, 2, 3, 4, 5, 6, 7, 8))
        db2.save_video_fingerprints([cached_fp])
        monkeypatch.setattr(storage_io, "is_drive_online", lambda _root: False)
        monkeypatch.setattr("mediaslim.db.database.is_drive_online", lambda _root: False)

        guard_timeout = DriveGuard(
            [str(folder)],
            timeout_seconds=0,
            stop_event=stop_event,
            logger=logging.getLogger("test_guard_timeout"),
            on_flush=lambda: flushed.append("timeout"),
        )
        with pytest.raises(DriveDisconnectedError):
            guard_timeout.handle_disconnect(str(v1), err)
        assert "timeout" in flushed

        db2.prune_missing_videos(
            [str(folder)], True, set(), logging.getLogger("test_prune"), stop_event
        )
        assert db2.video_cache_count() == 1
    finally:
        db2.close()


def test_video_settings_backward_compat_and_dialog():
    legacy = {"include_subfolders": False, "fingerprint_workers": 3}
    loaded = VideoDedupeSettings.from_dict(legacy)
    assert loaded.include_subfolders is False
    assert loaded.fingerprint_workers == 3
    assert loaded.io_mode == "auto"
    assert loaded.prefetch_buffer_mb == 256
    assert loaded.disconnect_wait_seconds == 180

    with pytest.raises(ValueError):
        VideoDedupeSettings.from_dict({"io_mode": "tape"})
    with pytest.raises(ValueError):
        VideoDedupeSettings.from_dict({"prefetch_buffer_mb": 16})
    with pytest.raises(ValueError):
        VideoDedupeSettings.from_dict({"disconnect_wait_seconds": 999})

    _ = QApplication.instance() or QApplication([])
    draft = VideoDedupeSettings.default_for_machine()
    dialog = VideoDedupeSettingsDialog(draft)
    try:
        idx = dialog.controls["io_mode"].findData("hdd")
        dialog.controls["io_mode"].setCurrentIndex(idx)
        dialog.controls["prefetch_buffer_mb"].setValue(512)
        dialog.controls["disconnect_wait_seconds"].setValue(90)
        dialog.apply()
        assert draft.io_mode == "hdd"
        assert draft.prefetch_buffer_mb == 512
        assert draft.disconnect_wait_seconds == 90
    finally:
        dialog.deleteLater()


def test_video_scanner_recovers_from_midscan_disconnect(tmp_path, monkeypatch):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe not available")

    folder = tmp_path / "disconnect_scan"
    folder.mkdir()
    v1 = folder / "clip1.mp4"
    v2 = folder / "clip2.mp4"
    _make_video("testsrc2=size=640x360:rate=24:duration=4", v1, 640, 360, crf=22)
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(v1),
            "-vf",
            "scale=320:180",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "26",
            str(v2),
        ],
        check=True,
    )

    orig_fp = video_scanner.fingerprint_video
    injected = {"done": False}
    offline = {"flag": False}

    def flaky_fp(file_info):
        if not injected["done"]:
            injected["done"] = True
            offline["flag"] = True
            raise OSError(errno.EINVAL, "Invalid argument")
        return orig_fp(file_info)

    poll_state = {"calls": 0}

    def fake_online(_root: str) -> bool:
        if not offline["flag"]:
            return True
        poll_state["calls"] += 1
        if poll_state["calls"] >= 4:
            offline["flag"] = False
            return True
        return False

    monkeypatch.setattr(video_scanner, "fingerprint_video", flaky_fp)
    monkeypatch.setattr(storage_io, "is_drive_online", fake_online)

    class _FastGuard(DriveGuard):
        def __init__(self, *args, **kwargs):
            kwargs["poll_interval"] = 0.02
            kwargs["stabilize_seconds"] = 0.02
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(video_scanner, "DriveGuard", _FastGuard)

    db = Database(tmp_path / "recover.db")
    try:
        settings = replace(
            VideoDedupeSettings.default_for_machine(),
            io_mode="hdd",
            disconnect_wait_seconds=5,
            fingerprint_workers=2,
        )
        progress_msgs: list[str] = []
        scanner = VideoScanner(db, settings, logging.getLogger("test_recover"))
        res = scanner.run(
            [str(folder)],
            progress=lambda p: progress_msgs.append(p.message),
        )
        assert not res.cancelled
        assert res.errors == []
        assert res.images == 2
        assert res.duplicate_groups == 1
        assert db.video_cache_count() == 2
        assert any("断开连接" in m for m in progress_msgs)
    finally:
        db.close()


def _seed_video_group(db: Database, entries: list[tuple[Path, int, int, int]]) -> int:
    """Insert synthetic VideoFingerprint entries (path, width, height, size) into one group."""
    import threading
    import numpy as np
    from mediaslim.dedupe.video_fingerprint import SAMPLE_COUNT, VideoFingerprint

    fps = [
        VideoFingerprint(
            path=str(path),
            file_size=size,
            mtime_ns=path.stat().st_mtime_ns,
            duration=10.0,
            width=width,
            height=height,
            fps=30.0,
            bitrate=size * 8,
            codec="h264",
            frame_hashes=(0,) * SAMPLE_COUNT,
            frame_valid=bytes([2] * SAMPLE_COUNT),
            frame_thumbs=np.zeros((SAMPLE_COUNT, 32, 32), dtype=np.uint8),
            frame_hists=np.zeros((SAMPLE_COUNT, 64), dtype=np.float32),
            preview_jpg=b"",
        )
        for path, width, height, size in entries
    ]
    db.save_video_fingerprints(fps)
    db.replace_video_groups([fps], threading.Event())
    return int(db.list_video_groups()[0]["id"])


def test_video_dedupe_settings_keep_mode_and_reclaimable_bytes(tmp_path):
    default_cfg = VideoDedupeSettings.from_dict({})
    assert default_cfg.keep_mode == "highest"
    assert default_cfg.keep_lowest is False

    lowest_cfg = VideoDedupeSettings.from_dict({"keep_mode": "lowest"})
    assert lowest_cfg.keep_mode == "lowest"
    assert lowest_cfg.keep_lowest is True

    with pytest.raises(ValueError):
        VideoDedupeSettings.from_dict({"keep_mode": "invalid"})

    db = Database(tmp_path / "reclaim.db")
    try:
        high = tmp_path / "high.mp4"
        low = tmp_path / "low.mp4"
        high.write_bytes(b"h" * 5000)
        low.write_bytes(b"l" * 1500)
        _seed_video_group(db, [(high, 1920, 1080, 5000), (low, 854, 480, 1500)])

        assert db.video_reclaimable_bytes(keep_lowest=False) == 1500
        assert db.video_reclaimable_bytes(keep_lowest=True) == 5000
    finally:
        db.close()


def test_auto_deduplicate_videos_keep_lowest(tmp_path):
    from mediaslim.dedupe.video_deletion import auto_deduplicate_videos

    db = Database(tmp_path / "autodel.db")
    try:
        high = tmp_path / "high.mp4"
        low = tmp_path / "low.mp4"
        high.write_bytes(b"h" * 4000)
        low.write_bytes(b"l" * 1200)
        _seed_video_group(db, [(high, 1920, 1080, 4000), (low, 640, 360, 1200)])

        stats = auto_deduplicate_videos(
            db, recycle=False, logger=logging.getLogger("test_keep_lowest"), keep_lowest=True
        )
        assert stats.count == 1
        assert stats.bytes == 4000
        assert stats.errors == 0
        assert not high.exists()
        assert low.exists()
        assert db.video_group_count() == 0
    finally:
        db.close()


def test_video_reviewer_keep_lowest_and_compare_signal(tmp_path):
    from PySide6.QtWidgets import QApplication, QDialog
    from mediaslim.ui.video_dedupe_reviewer import VideoReviewerDialog

    _app = QApplication.instance() or QApplication([])
    db = Database(tmp_path / "reviewer.db")
    try:
        high = tmp_path / "high.mp4"
        low = tmp_path / "low.mp4"
        high.write_bytes(b"h" * 3000)
        low.write_bytes(b"l" * 1000)
        _seed_video_group(db, [(high, 1920, 1080, 3000), (low, 640, 360, 1000)])

        settings = VideoDedupeSettings(keep_mode="lowest")
        dialog = VideoReviewerDialog(db, settings, logging.getLogger("test_reviewer"))
        try:
            assert len(dialog.cards) == 2
            # Default selection follows keep_mode="lowest" (cards[1] is lowest clarity)
            assert not dialog.cards[0].check.isChecked()
            assert dialog.cards[1].check.isChecked()

            dialog.select_best()
            assert dialog.cards[0].check.isChecked()
            assert not dialog.cards[1].check.isChecked()

            dialog.select_lowest()
            assert not dialog.cards[0].check.isChecked()
            assert dialog.cards[1].check.isChecked()

            emitted: list[tuple[str, str, float]] = []
            dialog.compare_requested.connect(
                lambda src, out, fps: emitted.append((src, out, fps))
            )
            dialog.compare_selected()
            assert dialog.result() == QDialog.DialogCode.Accepted
            assert len(emitted) == 1
            assert {emitted[0][0], emitted[0][1]} == {str(high), str(low)}
        finally:
            dialog.deleteLater()
    finally:
        db.close()
