"""Multi-frame perceptual fingerprinting and comparison for video deduplication."""

from __future__ import annotations

import math
import os
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from mediaslim.dedupe.filesystem import FileInfo, is_reparse_point, read_file_info
from mediaslim.dedupe.imaging import _phash64, hamming64
from mediaslim.dedupe.storage_io import (
    DriveDisconnectedError,
    DriveGuard,
    drive_root_key,
    is_disconnect_error,
    is_drive_online,
)
from mediaslim.dedupe.video_config import VideoDedupeSettings
from mediaslim.video.core import (
    VIDEO_EXTENSIONS,
    ffprobe_json,
    get_codec_name,
    get_duration,
    get_source_video_bitrate,
    get_video_stream,
    parse_fps,
)

VIDEO_ALGO_VERSION = 1
SAMPLE_POSITIONS: tuple[float, ...] = (0.10, 0.21, 0.32, 0.44, 0.56, 0.68, 0.79, 0.90)
SAMPLE_COUNT = len(SAMPLE_POSITIONS)
VIDEO_THUMB_SIDE = 32
VIDEO_HIST_BINS = 8 * 8
_PREVIEW_INDICES = (0, 2, 5, 7)
_PREVIEW_CELL_W = 128
_PREVIEW_CELL_H = 72
_FRAME_SOLID_STD_MIN = 6.0
_SINGLE_PASS_MAX_DURATION = 30.0
_FAST_DECODE_FLAGS: tuple[str, ...] = (
    "-skip_loop_filter",
    "all",
    "-skip_frame",
    "noref",
    "-flags2",
    "fast",
)
_FOURCC_CODEC_MAP: dict[str, str] = {
    "avc1": "h264",
    "h264": "h264",
    "x264": "h264",
    "hvc1": "hevc",
    "hev1": "hevc",
    "hevc": "hevc",
    "h265": "hevc",
    "vp09": "vp9",
    "vp90": "vp9",
    "vp08": "vp8",
    "vp80": "vp8",
    "av01": "av1",
    "mp4v": "mpeg4",
    "xvid": "mpeg4",
    "divx": "mpeg4",
}


@dataclass(slots=True)
class VideoFingerprint:
    """Compact multi-frame perceptual summary and clarity metadata for one video."""

    path: str
    file_size: int
    mtime_ns: int
    duration: float
    width: int
    height: int
    fps: float
    bitrate: int
    codec: str
    frame_hashes: tuple[int, ...]
    frame_valid: bytes  # len == SAMPLE_COUNT; 0=failed, 1=low-contrast, 2=informative
    frame_thumbs: np.ndarray  # shape (SAMPLE_COUNT, 32, 32), uint8
    frame_hists: np.ndarray  # shape (SAMPLE_COUNT, 64), float32
    preview_jpg: bytes = b""
    file_hash: str | None = None

    @property
    def file_info(self) -> FileInfo:
        return FileInfo(self.path, self.file_size, self.mtime_ns)


@dataclass(slots=True)
class VideoCompareMetrics:
    """Result of comparing two video fingerprints across temporal sample points."""

    same: bool
    matched_frames: int
    comparable_frames: int
    median_phash: float
    mean_hist_corr: float
    mean_mae: float
    mean_ssim: float
    offset: int
    reason: str


def video_quality_key(item: VideoFingerprint | dict | object) -> tuple[int, int, int, int]:
    """Rank videos from highest clarity to lowest: pixels > fps > bitrate > file size."""
    if isinstance(item, VideoFingerprint):
        pixels = item.width * item.height
        fps = round(item.fps) if item.fps > 0 else 0
        bitrate = max(0, int(item.bitrate))
        size = max(0, int(item.file_size))
        return (pixels, fps, bitrate, size)
    pixels = int(item["width"]) * int(item["height"])
    fps_val = float(item["fps"] or 0.0)
    fps = round(fps_val) if fps_val > 0 else 0
    bitrate = max(0, int(item["bitrate"] or 0))
    size = max(0, int(item["file_size"]))
    return (pixels, fps, bitrate, size)


def discover_videos(
    folders: list[str],
    include_subfolders: bool,
    stop_event: threading.Event | None = None,
    *,
    on_progress: Callable[[int], None] | None = None,
    drive_guard: DriveGuard | None = None,
) -> list[FileInfo]:
    """Discover regular video files without following nested symlinks or junctions."""
    out: list[FileInfo] = []
    seen_files: set[str] = set()
    seen_dirs: set[str] = set()
    pending = [os.path.realpath(folder) for folder in reversed(folders)]
    while pending:
        if stop_event is not None and stop_event.is_set():
            break
        directory = pending.pop()
        key = os.path.normcase(directory)
        if key in seen_dirs:
            continue
        seen_dirs.add(key)

        while True:
            try:
                with os.scandir(directory) as handle:
                    entries = sorted(
                        handle, key=lambda entry: os.path.normcase(entry.name)
                    )
                break
            except OSError as exc:
                if drive_guard is not None and drive_guard.handle_disconnect(directory, exc):
                    continue
                if is_disconnect_error(exc, directory):
                    raise DriveDisconnectedError(
                        drive_root_key(directory),
                        f"索引目录时磁盘断开连接：{directory}",
                    ) from exc
                raise

        subdirs: list[str] = []
        for entry in entries:
            if stop_event is not None and stop_event.is_set():
                return out
            try:
                if entry.is_symlink():
                    continue
                if include_subfolders and entry.is_dir(follow_symlinks=False):
                    if os.name != "nt" or not is_reparse_point(
                        entry.stat(follow_symlinks=False)
                    ):
                        subdirs.append(entry.path)
                    continue
                if os.path.splitext(entry.name)[1].lower() not in VIDEO_EXTENSIONS:
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                file_key = os.path.normcase(entry.path)
                if file_key in seen_files:
                    continue
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError as exc:
                if drive_guard is not None and drive_guard.handle_disconnect(
                    entry.path, exc
                ):
                    pending.append(directory)
                    seen_dirs.discard(key)
                    break
                continue
            except OSError as exc:
                if drive_guard is not None and drive_guard.handle_disconnect(
                    entry.path, exc
                ):
                    pending.append(directory)
                    seen_dirs.discard(key)
                    break
                if is_disconnect_error(exc, entry.path):
                    raise DriveDisconnectedError(
                        drive_root_key(entry.path),
                        f"索引文件时磁盘断开连接：{entry.path}",
                    ) from exc
                continue
            if not is_reparse_point(info):
                out.append(FileInfo(entry.path, info.st_size, info.st_mtime_ns))
                seen_files.add(file_key)
                if on_progress is not None and len(out) % 250 == 0:
                    on_progress(len(out))
        else:
            if subdirs:
                pending.extend(reversed(subdirs))
    if on_progress is not None:
        on_progress(len(out))
    return out


def _video_histogram(bgr: np.ndarray) -> np.ndarray:
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    hist = cv2.calcHist([hsv], [0, 1], None, [8, 8], [0, 180, 0, 256]).ravel()
    hist -= hist.mean()
    magnitude = float(np.linalg.norm(hist))
    if magnitude:
        hist /= magnitude
    return hist.astype(np.float32, copy=False)


def _extract_frame_bgr(path: str, timestamp: float) -> np.ndarray | None:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{max(0.0, timestamp):.3f}",
        "-i",
        path,
        "-frames:v",
        "1",
        "-vf",
        "scale=160:160:force_original_aspect_ratio=decrease",
        "-f",
        "image2pipe",
        "-vcodec",
        "png",
        "pipe:1",
    ]
    try:
        completed = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=12,
            creationflags=creationflags,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0 or not completed.stdout:
        return None
    buffer = np.frombuffer(completed.stdout, dtype=np.uint8)
    image = cv2.imdecode(buffer, cv2.IMREAD_COLOR)
    if image is None or image.size == 0:
        return None
    return image


def _build_contact_sheet(frames: list[np.ndarray | None]) -> bytes:
    selected = [frames[idx] for idx in _PREVIEW_INDICES if idx < len(frames) and frames[idx] is not None]
    if not selected:
        selected = [frame for frame in frames if frame is not None][:4]
    if not selected:
        return b""
    gap = 2
    panels = len(selected)
    sheet = np.full(
        (_PREVIEW_CELL_H, panels * _PREVIEW_CELL_W + max(0, panels - 1) * gap, 3),
        24,
        dtype=np.uint8,
    )
    for idx, frame in enumerate(selected):
        h, w = frame.shape[:2]
        scale = min(_PREVIEW_CELL_W / max(1, w), _PREVIEW_CELL_H / max(1, h))
        nw = max(1, round(w * scale))
        nh = max(1, round(h * scale))
        resized = cv2.resize(frame, (nw, nh), interpolation=cv2.INTER_AREA)
        x0 = idx * (_PREVIEW_CELL_W + gap) + (_PREVIEW_CELL_W - nw) // 2
        y0 = (_PREVIEW_CELL_H - nh) // 2
        sheet[y0 : y0 + nh, x0 : x0 + nw] = resized
    ok, encoded = cv2.imencode(".jpg", sheet, [int(cv2.IMWRITE_JPEG_QUALITY), 82])
    return encoded.tobytes() if ok else b""


def _probe_video_metadata(
    path: str,
    file_size: int,
) -> tuple[int, int, float, float, int, str]:
    """Read video dimensions, duration, fps, bitrate, and codec via cv2 with ffprobe fallback."""
    cap = cv2.VideoCapture(path, cv2.CAP_FFMPEG)
    if cap.isOpened():
        try:
            width = int(round(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0))
            height = int(round(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0))
            fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
            frame_count = float(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0.0)
            orient_prop = getattr(cv2, "CAP_PROP_ORIENTATION_META", None)
            orientation = int(round(cap.get(orient_prop) or 0)) if orient_prop is not None else 0
            fourcc_int = int(cap.get(cv2.CAP_PROP_FOURCC) or 0)
            raw_fourcc = (
                "".join(chr((fourcc_int >> (8 * i)) & 0xFF) for i in range(4))
                .strip("\x00 ")
                .lower()
            )
            codec = _FOURCC_CODEC_MAP.get(raw_fourcc, raw_fourcc)
            duration = (frame_count / fps) if (fps > 0.0 and frame_count > 0.0) else 0.0
            if (
                width > 0
                and height > 0
                and math.isfinite(fps)
                and fps > 0.0
                and math.isfinite(duration)
                and duration > 0.0
                and abs(orientation) % 180 == 0
            ):
                bitrate = int(file_size * 8 / duration) if file_size > 0 else 0
                return width, height, duration, fps, bitrate, codec
        finally:
            cap.release()

    path_obj = Path(path)
    raw = ffprobe_json(path_obj)
    if not raw:
        root = drive_root_key(path)
        if not is_drive_online(root):
            raise DriveDisconnectedError(root, f"磁盘 {root} 断开连接：{path}")
        raise ValueError(f"无法通过 ffprobe 读取视频：{path}")
    stream = get_video_stream(raw)
    if not stream:
        raise ValueError(f"文件不包含视频流：{path}")
    width = int(stream.get("width") or 0)
    height = int(stream.get("height") or 0)
    duration = get_duration(raw)
    if width <= 0 or height <= 0 or duration is None or duration <= 0:
        raise ValueError(f"视频分辨率或时长无效：{path}")
    fps = parse_fps(str(stream.get("avg_frame_rate") or "")) or 0.0
    bitrate = int(get_source_video_bitrate(raw, path_obj) or 0)
    codec = get_codec_name(raw) or str(stream.get("codec_name") or "").lower()
    return width, height, float(duration), float(fps), bitrate, codec


def _parse_ppm_stream(data: bytes) -> list[np.ndarray]:
    """Decode concatenated binary PPM (P6) frames produced by ffmpeg pipe:1."""
    frames: list[np.ndarray] = []
    pos = 0
    total = len(data)
    whitespace = b" \t\r\n"
    while pos < total:
        if data[pos : pos + 2] != b"P6":
            break
        pos += 2
        tokens: list[int] = []
        while len(tokens) < 3 and pos < total:
            while pos < total and data[pos] in whitespace:
                pos += 1
            if pos < total and data[pos] == 35:  # '#' comment line
                while pos < total and data[pos] != 10:
                    pos += 1
                continue
            start = pos
            while pos < total and data[pos] not in whitespace:
                pos += 1
            if pos > start:
                try:
                    tokens.append(int(data[start:pos]))
                except ValueError:
                    return frames
        if len(tokens) < 3 or pos >= total:
            break
        pos += 1  # single whitespace separator after maxval
        w, h, maxval = tokens
        if maxval != 255 or w <= 0 or h <= 0:
            break
        size = w * h * 3
        if pos + size > total:
            break
        rgb = np.frombuffer(data, dtype=np.uint8, count=size, offset=pos).reshape(h, w, 3)
        frames.append(cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR))
        pos += size
    return frames


def _run_ffmpeg_ppm(command: list[str], timeout: int) -> list[np.ndarray]:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        completed = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            creationflags=creationflags,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if completed.returncode != 0 or not completed.stdout:
        return []
    return _parse_ppm_stream(completed.stdout)


def _extract_frames_single_pass(
    path: str, timestamps: list[float]
) -> list[np.ndarray | None]:
    terms = [
        f"(gte(t\\,{t:.3f})*(isnan(prev_t)+lt(prev_t\\,{t:.3f})))"
        for t in timestamps
    ]
    vf = (
        f"setpts=PTS-STARTPTS,select={'+'.join(terms)},"
        "scale=160:160:force_original_aspect_ratio=decrease"
    )
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        *_FAST_DECODE_FLAGS,
        "-i",
        path,
        "-an",
        "-sn",
        "-dn",
        "-vf",
        vf,
        "-fps_mode",
        "passthrough",
        "-frames:v",
        str(len(timestamps)),
        "-f",
        "image2pipe",
        "-vcodec",
        "ppm",
        "pipe:1",
    ]
    decoded = _run_ffmpeg_ppm(command, timeout=25)
    return [
        decoded[i] if i < len(decoded) else None for i in range(len(timestamps))
    ]


def _extract_frames_multi_seek(
    path: str, timestamps: list[float]
) -> list[np.ndarray | None]:
    command = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
    for ts in timestamps:
        command.extend([*_FAST_DECODE_FLAGS, "-ss", f"{max(0.0, ts):.3f}", "-i", path])
    filters = [
        f"[{i}:v]trim=end_frame=1,scale=160:160:force_original_aspect_ratio=decrease,setsar=1[v{i}]"
        for i in range(len(timestamps))
    ]
    concat = "".join(f"[v{i}]" for i in range(len(timestamps))) + (
        f"concat=n={len(timestamps)}:v=1:a=0[out]"
    )
    command.extend(
        [
            "-filter_complex",
            ";".join([*filters, concat]),
            "-map",
            "[out]",
            "-fps_mode",
            "passthrough",
            "-f",
            "image2pipe",
            "-vcodec",
            "ppm",
            "pipe:1",
        ]
    )
    decoded = _run_ffmpeg_ppm(command, timeout=30)
    return [
        decoded[i] if i < len(decoded) else None for i in range(len(timestamps))
    ]


def fingerprint_video(file: str | os.PathLike[str] | FileInfo) -> VideoFingerprint:
    """Probe metadata and compute deterministic multi-frame perceptual hashes for a video."""
    info = file if isinstance(file, FileInfo) else read_file_info(os.fspath(file))
    width, height, duration, fps, bitrate, codec = _probe_video_metadata(
        info.path, info.file_size
    )

    hashes: list[int] = [0] * SAMPLE_COUNT
    valid = bytearray(SAMPLE_COUNT)
    thumbs = np.zeros((SAMPLE_COUNT, VIDEO_THUMB_SIDE, VIDEO_THUMB_SIDE), dtype=np.uint8)
    hists = np.zeros((SAMPLE_COUNT, VIDEO_HIST_BINS), dtype=np.float32)

    timestamps = [
        min(max(0.0, duration - 0.05), duration * pos) for pos in SAMPLE_POSITIONS
    ]
    decoded_frames = (
        _extract_frames_single_pass(info.path, timestamps)
        if duration <= _SINGLE_PASS_MAX_DURATION
        else _extract_frames_multi_seek(info.path, timestamps)
    )
    if sum(1 for frame in decoded_frames if frame is not None) < 6:
        for idx, timestamp in enumerate(timestamps):
            if decoded_frames[idx] is not None:
                continue
            bgr = _extract_frame_bgr(info.path, timestamp)
            if bgr is None and timestamp > 0.2:
                bgr = _extract_frame_bgr(info.path, max(0.0, timestamp - 0.15))
            decoded_frames[idx] = bgr

    decoded_count = 0
    for idx, bgr in enumerate(decoded_frames):
        if bgr is None:
            continue
        decoded_count += 1
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        valid[idx] = 2 if float(np.std(gray)) >= _FRAME_SOLID_STD_MIN else 1
        hashes[idx] = _phash64(gray)
        thumbs[idx] = cv2.resize(
            gray, (VIDEO_THUMB_SIDE, VIDEO_THUMB_SIDE), interpolation=cv2.INTER_AREA
        )
        hists[idx] = _video_histogram(bgr)

    if decoded_count < 2:
        root = drive_root_key(info.path)
        if not is_drive_online(root):
            raise DriveDisconnectedError(root, f"磁盘 {root} 断开连接：{info.path}")
        raise ValueError(f"无法解码足够的视频采样帧（仅成功 {decoded_count} 帧）：{info.path}")

    return VideoFingerprint(
        path=info.path,
        file_size=info.file_size,
        mtime_ns=info.mtime_ns,
        duration=float(duration),
        width=width,
        height=height,
        fps=float(fps),
        bitrate=int(bitrate),
        codec=codec,
        frame_hashes=tuple(hashes),
        frame_valid=bytes(valid),
        frame_thumbs=thumbs,
        frame_hists=hists,
        preview_jpg=_build_contact_sheet(decoded_frames),
    )


def _thumb_ssim(a: np.ndarray, b: np.ndarray) -> float:
    a32 = a.astype(np.float32)
    b32 = b.astype(np.float32)
    c1 = (0.01 * 255) ** 2
    c2 = (0.03 * 255) ** 2
    mu1 = cv2.GaussianBlur(a32, (5, 5), 1.0)
    mu2 = cv2.GaussianBlur(b32, (5, 5), 1.0)
    mu1_sq = mu1 * mu1
    mu2_sq = mu2 * mu2
    mu12 = mu1 * mu2
    sigma1_sq = cv2.GaussianBlur(a32 * a32, (5, 5), 1.0) - mu1_sq
    sigma2_sq = cv2.GaussianBlur(b32 * b32, (5, 5), 1.0) - mu2_sq
    sigma12 = cv2.GaussianBlur(a32 * b32, (5, 5), 1.0) - mu12
    num = (2.0 * mu12 + c1) * (2.0 * sigma12 + c2)
    den = (mu1_sq + mu2_sq + c1) * (sigma1_sq + sigma2_sq + c2) + 1e-12
    return float(np.mean(num / den))


def compare_video_fingerprints(
    a: VideoFingerprint,
    b: VideoFingerprint,
    settings: VideoDedupeSettings,
    *,
    early_exit: bool = False,
) -> VideoCompareMetrics:
    """Compare two videos across temporal sample points, tolerating small seek drift."""
    dur_diff = abs(a.duration - b.duration)
    dur_limit = max(
        settings.duration_tol_seconds,
        min(a.duration, b.duration) * settings.duration_tol_ratio,
    )
    if dur_diff > dur_limit:
        return VideoCompareMetrics(False, 0, 0, 64.0, 0.0, 255.0, 0.0, 0, "时长差异超出容差")

    ar_a = a.width / max(1, a.height)
    ar_b = b.width / max(1, b.height)
    if abs(ar_a - ar_b) > settings.aspect_ratio_rel_tol * max(ar_a, ar_b):
        return VideoCompareMetrics(False, 0, 0, 64.0, 0.0, 255.0, 0.0, 0, "宽高比不同")

    best: VideoCompareMetrics | None = None
    for delta in (0, -1, 1):
        decoded_pairs = [
            (idx, idx + delta)
            for idx in range(SAMPLE_COUNT)
            if 0 <= idx + delta < SAMPLE_COUNT
            and a.frame_valid[idx] >= 1
            and b.frame_valid[idx + delta] >= 1
        ]
        informative_pairs = [
            (ia, ib)
            for ia, ib in decoded_pairs
            if a.frame_valid[ia] == 2 and b.frame_valid[ib] == 2
        ]
        pairs = (
            informative_pairs
            if len(informative_pairs) >= min(settings.min_matched_frames, len(decoded_pairs))
            else decoded_pairs
        )
        comparable = len(pairs)
        if comparable < 2:
            continue

        required = min(settings.min_matched_frames, comparable)
        min_needed = max(
            required,
            math.ceil(settings.min_match_ratio * comparable - 1e-12),
        )
        dists = [hamming64(a.frame_hashes[ia], b.frame_hashes[ib]) for ia, ib in pairs]
        median_dist = float(np.median(dists))

        if early_exit:
            phash_ok = sum(1 for d in dists if d <= settings.frame_phash_max_dist)
            if phash_ok < min_needed or median_dist > settings.median_phash_max_dist:
                candidate = VideoCompareMetrics(
                    False,
                    0,
                    comparable,
                    median_dist,
                    0.0,
                    255.0,
                    0.0,
                    delta,
                    "未达 pHash 初筛阈值",
                )
                if best is None or (
                    (candidate.same, candidate.matched_frames, -candidate.median_phash)
                    > (best.same, best.matched_frames, -best.median_phash)
                ):
                    best = candidate
                continue

        corrs: list[float] = []
        maes: list[float] = []
        ssims: list[float] = []
        matched = 0
        remaining = comparable
        aborted = False

        for (ia, ib), dist in zip(pairs, dists, strict=True):
            remaining -= 1
            if early_exit and dist > settings.frame_phash_max_dist:
                if matched + remaining < min_needed:
                    aborted = True
                    break
                continue
            ha = a.frame_hists[ia]
            hb = b.frame_hists[ib]
            if not np.any(ha) and not np.any(hb):
                corr = 1.0
            else:
                corr = float(np.dot(ha, hb))
            if early_exit and corr < settings.min_hist_corr:
                if matched + remaining < min_needed:
                    aborted = True
                    break
                continue
            ta = a.frame_thumbs[ia]
            tb = b.frame_thumbs[ib]
            mae = float(np.mean(np.abs(ta.astype(np.int16) - tb.astype(np.int16))))
            if early_exit and mae > settings.max_thumb_mae:
                if matched + remaining < min_needed:
                    aborted = True
                    break
                continue
            ssim = _thumb_ssim(ta, tb)
            if early_exit and ssim < settings.min_thumb_ssim:
                if matched + remaining < min_needed:
                    aborted = True
                    break
                continue

            corrs.append(corr)
            maes.append(mae)
            ssims.append(ssim)
            if (
                dist <= settings.frame_phash_max_dist
                and corr >= settings.min_hist_corr
                and mae <= settings.max_thumb_mae
                and ssim >= settings.min_thumb_ssim
            ):
                matched += 1
            if early_exit and (matched + remaining < min_needed):
                aborted = True
                break

        mean_corr = float(np.mean(corrs)) if corrs else 0.0
        mean_mae = float(np.mean(maes)) if maes else 255.0
        mean_ssim = float(np.mean(ssims)) if ssims else 0.0
        same = (
            not aborted
            and matched >= required
            and (matched / comparable) >= settings.min_match_ratio
            and median_dist <= settings.median_phash_max_dist
        )
        reason = (
            f"匹配 {matched}/{comparable} 帧 · 中位 pHash={median_dist:.1f}"
            if same
            else f"未达阈值：匹配 {matched}/{comparable} 帧 · 中位 pHash={median_dist:.1f}"
        )
        candidate = VideoCompareMetrics(
            same,
            matched,
            comparable,
            median_dist,
            mean_corr,
            mean_mae,
            mean_ssim,
            delta,
            reason,
        )
        if best is None or (
            (candidate.same, candidate.matched_frames, -candidate.median_phash)
            > (best.same, best.matched_frames, -best.median_phash)
        ):
            best = candidate

    if best is None:
        return VideoCompareMetrics(False, 0, 0, 64.0, 0.0, 255.0, 0.0, 0, "有效采样帧不足")
    return best
