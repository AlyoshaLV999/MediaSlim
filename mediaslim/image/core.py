"""Probe images and encode validated, exclusively published outputs with FFmpeg."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from functools import lru_cache
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from mediaslim.audio.core import archive_audio_output
from mediaslim.video.archive import _publish_unoccupied
from mediaslim.video.core import UserCancelled

IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".jxl", ".bmp", ".tif", ".tiff"})
OUTPUT_FORMATS = {"jxl": (".jxl", "libjxl"), "png": (".png", "png"),
                  "webp": (".webp", "libwebp"), "jpeg": (".jpg", "mjpeg")}


def matches_output_format(source: Path, format_key: str) -> bool:
    """Treat .jpeg and .jpg as the same format for auto-skip decisions."""
    return (source.suffix.lower() in {".jpg", ".jpeg"} if format_key == "jpeg"
            else source.suffix.lower() == OUTPUT_FORMATS[format_key][0])


@dataclass(frozen=True)
class ImageOptions:
    """Per-task snapshot; quality is 1–100 and effort is 1–9."""

    format_key: str
    quality: int
    effort: int
    lossless: bool
    output_dir: Path

    def validate(self) -> None:
        if not isinstance(self.output_dir, Path):
            raise ValueError("图像输出目录须为路径")
        if self.format_key not in OUTPUT_FORMATS:
            raise ValueError("不支持的图像输出格式")
        if type(self.quality) is not int or not 1 <= self.quality <= 100:
            raise ValueError("图像质量须在 1–100 之间")
        if type(self.effort) is not int or not 1 <= self.effort <= 9:
            raise ValueError("图像编码强度须在 1–9 之间")
        if type(self.lossless) is not bool or self.format_key == "png" and not self.lossless:
            raise ValueError("PNG 仅支持无损；请启用无损选项")
        if self.lossless and self.format_key == "jpeg":
            raise ValueError("普通 JPEG 不支持无损；请选择 JPEG XL、PNG 或 WebP")


@dataclass(frozen=True)
class ImageInfo:
    """Properties measured from the first still frame of a source image."""

    width: int
    height: int
    codec: str
    pixel_format: str
    bit_depth: int
    alpha: bool
    size_bytes: int


def collect_images(paths: list[Path], recursive: bool, output_dir: Path) -> Iterator[Path]:
    """Yield supported sources without following directory symlinks or the output tree."""
    output = output_dir.resolve()
    for path in paths:
        if path.is_symlink():
            continue
        if path.is_file():
            if path.suffix.lower() in IMAGE_EXTENSIONS and path.resolve().parent != output:
                yield path.resolve()
        elif path.is_dir():
            root = path.resolve()
            if root == output:
                continue
            if recursive:
                for directory, folders, files in os.walk(root, followlinks=False):
                    folders[:] = [name for name in folders if not (Path(directory) / name).is_symlink()
                                  and (Path(directory) / name).resolve() != output]
                    for name in files:
                        candidate = Path(directory) / name
                        if candidate.suffix.lower() in IMAGE_EXTENSIONS and not candidate.is_symlink():
                            yield candidate
            else:
                with os.scandir(root) as entries:
                    for entry in entries:
                        if not entry.is_symlink() and entry.is_file() and Path(entry.name).suffix.lower() in IMAGE_EXTENSIONS:
                            yield Path(entry.path)


def probe_image(path: Path) -> ImageInfo:
    """Read actual image dimensions, pixel format and depth; reject undecodable files."""
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=codec_name,width,height,pix_fmt,bits_per_raw_sample", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=20, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f"图像探测不可用：{path.name}：{error}") from error
    if result.returncode:
        raise ValueError(f"图像探测失败：{path.name}：{result.stderr[-300:]}")
    streams = json.loads(result.stdout).get("streams", [])
    if not streams:
        raise ValueError(f"无法解码图像：{path.name}")
    stream = streams[0]
    try:
        width, height = int(stream["width"]), int(stream["height"])
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError(f"图像尺寸信息无效：{path.name}") from error
    if width <= 0 or height <= 0:
        raise ValueError("图像尺寸无效")
    pixel = str(stream.get("pix_fmt") or "未知")
    depth = stream.get("bits_per_raw_sample")
    if depth and str(depth).isdigit():
        depth = int(depth)
    else:
        match = re.search(r"(?:p|gray|ya)(10|12|14|16)(?:le|be)?", pixel)
        depth = int(match.group(1)) if match else (16 if any(n in pixel for n in ("16", "48", "64")) else 8)
    alpha = pixel.startswith(("rgba", "bgra", "argb", "abgr", "yuva", "ya", "gbrap", "pal"))
    return ImageInfo(width, height, str(stream.get("codec_name") or "未知"), pixel,
                     depth, alpha, path.stat().st_size)


def _pixel_format(info: ImageInfo) -> str:
    if info.bit_depth > 16:
        raise ValueError("暂不支持高于 16 位的无损图像")
    gray = info.pixel_format.startswith(("gray", "ya"))
    if gray:
        return ("ya16le" if info.bit_depth > 8 else "ya8") if info.alpha else (
            "gray16le" if info.bit_depth > 8 else "gray")
    return ("rgba64le" if info.bit_depth > 8 else "rgba") if info.alpha else (
        "rgb48le" if info.bit_depth > 8 else "rgb24")


def _decoded_digest(path: Path, pixel_format: str, control: object | None) -> bytes:
    """Hash decoded pixels in bounded chunks for an exact lossless check."""
    process = subprocess.Popen(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(path),
         "-map", "0:v:0", "-frames:v", "1", "-pix_fmt", pixel_format,
         "-f", "rawvideo", "pipe:1"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    digest = hashlib.sha256()
    try:
        assert process.stdout is not None
        while True:
            if control and control.cancel_requested.is_set():
                raise UserCancelled("任务已停止")
            chunk = process.stdout.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
        try:
            result = process.wait(timeout=10)
        except subprocess.TimeoutExpired as error:
            raise RuntimeError(f"图像像素校验超时：{path.name}") from error
        if result:
            raise RuntimeError(f"图像像素校验解码失败：{path.name}")
        return digest.digest()
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
        if process.stdout:
            process.stdout.close()


@lru_cache(maxsize=1)
def _available_encoders() -> frozenset[str]:
    """Cache this FFmpeg executable's supported encoders for a running session."""
    try:
        result = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"],
                                capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f"无法查询 FFmpeg 编码器：{error}") from error
    if result.returncode:
        raise RuntimeError(f"FFmpeg 编码器查询失败：{result.stderr[-300:]}")
    return frozenset(parts[1] for line in result.stdout.splitlines()
                     if len(parts := line.split()) >= 2 and parts[0].startswith("V"))


def convert_image(source: Path, options: ImageOptions, info: ImageInfo,
                  control: object | None = None) -> Path:
    """Encode a single frame, verify it, and publish without overwriting existing files."""
    options.validate()
    if not source.is_file() or source.suffix.lower() not in IMAGE_EXTENSIONS:
        raise ValueError("源图像不存在或格式不受支持")
    if options.format_key == "jpeg" and info.alpha:
        raise ValueError("源图像包含透明度，JPEG 会丢失透明通道；请选择其他格式")
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        raise RuntimeError("图像转换需要 FFmpeg 和 FFprobe 位于 PATH")
    if control and control.cancel_requested.is_set():
        raise UserCancelled("任务已停止")
    extension, encoder = OUTPUT_FORMATS[options.format_key]
    if encoder not in _available_encoders():
        raise RuntimeError(f"当前 FFmpeg 不支持 {encoder} 编码器，请安装包含该编码器的构建")
    if options.lossless and options.format_key == "jxl" and info.bit_depth > 16:
        raise ValueError("JPEG XL 无损预设暂不支持该源位深")
    options.output_dir.mkdir(parents=True, exist_ok=True)
    safe_stem = source.stem.encode("utf-8", errors="surrogateescape")[:150].decode(
        "utf-8", errors="ignore") or "image"
    fd, name = tempfile.mkstemp(prefix=f".{safe_stem}_image-", suffix=extension, dir=options.output_dir)
    os.close(fd)
    temporary = Path(name)
    try:
        command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                   "-i", str(source), "-map", "0:v:0", "-frames:v", "1", "-an", "-sn",
                   "-c:v", encoder]
        if options.lossless:
            command += ["-pix_fmt", _pixel_format(info)]
        if options.format_key == "jxl":
            command += ["-distance", "0" if options.lossless else f"{(100 - options.quality) * 0.1 + .1:.2f}",
                        "-effort", str(options.effort)]
            if options.lossless:
                command += ["-modular", "1"]
        elif options.format_key == "png":
            command += ["-compression_level", str(options.effort)]
        elif options.format_key == "webp":
            command += ["-lossless", "1" if options.lossless else "0",
                        "-quality", str(options.quality), "-compression_level", str(min(options.effort - 1, 6))]
        else:
            command += ["-q:v", str(max(2, round((101 - options.quality) * 0.3)))]
        process = subprocess.Popen(command + [str(temporary)], stdout=subprocess.DEVNULL,
                                   stderr=subprocess.PIPE)
        try:
            while process.poll() is None:
                if control and control.cancel_requested.is_set():
                    process.kill()
                    raise UserCancelled("任务已停止")
                try:
                    process.wait(timeout=.1)
                except subprocess.TimeoutExpired:
                    pass
            error = (process.stderr.read() if process.stderr else b"").decode(errors="replace")
            if process.returncode:
                raise RuntimeError(f"图像编码失败：{error[-600:]}")
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
            if process.stderr:
                process.stderr.close()
        verified = probe_image(temporary)
        if (verified.width, verified.height) != (info.width, info.height) or not verified.size_bytes:
            raise RuntimeError("输出图像尺寸或文件内容校验失败")
        if info.alpha and not verified.alpha:
            raise RuntimeError("输出图像丢失透明通道，拒绝发布")
        if options.lossless:
            fmt = _pixel_format(info)
            if _decoded_digest(source, fmt, control) != _decoded_digest(temporary, fmt, control):
                raise RuntimeError("解码像素与源图不同，拒绝作为无损结果发布")
        if control and control.cancel_requested.is_set():
            raise UserCancelled("任务已停止")
        for index in range(10001):
            suffix = "" if index == 0 else f"_{index}"
            target = options.output_dir / f"{safe_stem}{suffix}{extension}"
            try:
                _publish_unoccupied(temporary, target)
                return target
            except FileExistsError:
                continue
        raise FileExistsError("输出目录中同名图像过多")
    finally:
        temporary.unlink(missing_ok=True)


def archive_image_output(source: Path, output: Path,
                         source_before: os.stat_result) -> tuple[str, Path | None, str]:
    """Apply the same smaller-only guarded replacement policy as audio conversion."""
    return archive_audio_output(source, output, source_before, kind="图像")
