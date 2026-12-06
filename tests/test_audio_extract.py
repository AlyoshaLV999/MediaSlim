"""Tests for video-to-audio extraction backend (refactored from video2sound.py)."""

import shutil
import subprocess
from pathlib import Path

import pytest

from mediaslim.audio.extract import (
    ExtractOptions,
    build_extract_command,
    extract_audio_from_video,
    probe_extract_source,
    resolve_copy_extension,
)


def test_extract_options_and_commands(tmp_path):
    src = tmp_path / "clip.mp4"
    out = tmp_path / "clip.aac"

    assert resolve_copy_extension("aac") == ".aac"
    assert resolve_copy_extension("opus") == ".opus"
    assert resolve_copy_extension(None) == ".aac"

    cmd_copy = build_extract_command(src, out, "copy")
    assert "-vn" in cmd_copy
    assert cmd_copy[cmd_copy.index("-acodec") + 1] == "copy"

    cmd_fallback = build_extract_command(src, out, "copy", force_reencode_aac=True)
    assert cmd_fallback[cmd_fallback.index("-acodec") + 1] == "aac"

    with pytest.raises(ValueError):
        ExtractOptions(format_key="unknown").validate()
    with pytest.raises(ValueError):
        ExtractOptions(format_key="copy", output_mode="output_dir", output_dir=None).validate()


def test_ffmpeg_extract_copy_and_mp3(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe not available")

    video = tmp_path / "sample.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=c=black:s=160x90:d=0.4",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=0.4",
            "-c:v", "libx264", "-c:a", "aac", "-shortest", str(video),
        ],
        check=True,
    )

    media, codec = probe_extract_source(video)
    assert codec == "aac"
    assert media.duration_seconds is not None and media.duration_seconds > 0.2

    res1 = extract_audio_from_video(
        video,
        ExtractOptions(format_key="copy", output_mode="alongside"),
        duration_seconds=media.duration_seconds,
        audio_codec=codec,
    )
    assert res1["status"] == "success"
    assert res1["mode_used"] == "copy"
    assert Path(res1["output"]).is_file()
    assert Path(res1["output"]).parent == tmp_path

    # Second run with overwrite=False reserves a distinct filename without clobbering.
    res2 = extract_audio_from_video(
        video,
        ExtractOptions(format_key="copy", output_mode="alongside", overwrite=False),
        duration_seconds=media.duration_seconds,
        audio_codec=codec,
    )
    assert res2["status"] == "success"
    assert Path(res2["output"]) != Path(res1["output"])

    out_dir = tmp_path / "out"
    res3 = extract_audio_from_video(
        video,
        ExtractOptions(format_key="mp3", output_mode="output_dir", output_dir=out_dir),
        duration_seconds=media.duration_seconds,
        audio_codec=codec,
    )
    assert res3["status"] == "success"
    assert res3["mode_used"] == "reencode"
    assert Path(res3["output"]).suffix == ".mp3"
    assert Path(res3["output"]).parent == out_dir
