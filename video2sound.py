#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CLI entry point for video-to-audio extraction, backed by mediaslim.audio.extract."""

from __future__ import annotations

import argparse
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from mediaslim.audio.extract import (
    EXTRACT_FORMATS,
    ExtractOptions,
    collect_extractable_videos,
    extract_audio_from_video,
    probe_extract_source,
    remove_source_videos,
)
from mediaslim.video.core import VIDEO_EXTENSIONS, command_exists


def check_ffmpeg() -> bool:
    """Check whether ffmpeg and ffprobe are available on PATH."""
    return command_exists("ffmpeg") and command_exists("ffprobe")


def extract_audio(video_path: str, format_key: str = "copy") -> tuple[bool, str, str]:
    """Extract audio from a single video file alongside the source."""
    source = Path(video_path)
    media, audio_codec = probe_extract_source(source)
    result = extract_audio_from_video(
        source,
        ExtractOptions(format_key=format_key, output_mode="alongside", overwrite=True),
        duration_seconds=media.duration_seconds,
        audio_codec=audio_codec,
    )
    if result["status"] == "success":
        print(f"✓ {result['message']}: {source.name} -> {Path(result['output']).name}")
        return True, str(source), str(result["output"])
    print(f"✗ 提取失败: {source.name} ({result['message']})")
    return False, str(source), ""


def find_video_files(directory: str, *, recursive: bool = False) -> list[str]:
    """Find video files inside a directory."""
    return [str(p) for p in collect_extractable_videos(Path(directory), recursive=recursive)]


def process_videos(
    video_files: list[str],
    max_workers: int = 4,
    format_key: str = "copy",
) -> list[tuple[bool, str, str]]:
    """Extract audio concurrently across multiple videos."""
    results: list[tuple[bool, str, str]] = []
    with ThreadPoolExecutor(max_workers=max(1, max_workers)) as executor:
        futures = [executor.submit(extract_audio, video, format_key) for video in video_files]
        for future in as_completed(futures):
            results.append(future.result())
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="从视频文件提取音频（MediaSlim CLI）")
    parser.add_argument("--path", help="输入视频文件或文件夹路径")
    parser.add_argument("--recursive", action="store_true", help="递归处理子目录")
    parser.add_argument(
        "--format",
        choices=tuple(EXTRACT_FORMATS),
        default="copy",
        help="提取输出格式，默认 copy（无损直出，不兼容时回退 AAC 192k）",
    )
    parser.add_argument("--workers", type=int, default=4, help="最大并发数，默认 4")
    parser.add_argument("--yes-delete", action="store_true", help="提取成功后自动移入回收站删除源视频")
    args = parser.parse_args()

    print("=" * 60)
    print("视频音频分离工具 (MediaSlim)")
    print("=" * 60)

    if not check_ffmpeg():
        print("错误: 未检测到 ffmpeg / ffprobe，请先安装 FFmpeg 并加入 PATH")
        sys.exit(1)

    raw_path = args.path or input("请输入视频文件或目录路径: ").strip().strip('"')
    if not raw_path:
        print("错误: 未提供输入路径")
        sys.exit(1)

    path_obj = Path(raw_path)
    if not path_obj.exists():
        print(f"错误: 路径不存在: {raw_path}")
        sys.exit(1)

    if path_obj.is_file():
        if path_obj.suffix.lower() not in VIDEO_EXTENSIONS:
            print(f"警告: {path_obj.name} 可能不是常见视频格式")
        video_files = [str(path_obj)]
    else:
        video_files = find_video_files(str(path_obj), recursive=args.recursive)
        if not video_files:
            print(f"错误: 在目录 {raw_path} 中未找到视频文件")
            sys.exit(1)

    max_workers = min(max(1, args.workers), len(video_files))
    results = (
        [extract_audio(video_files[0], args.format)]
        if len(video_files) == 1
        else process_videos(video_files, max_workers=max_workers, format_key=args.format)
    )
    successful = [r for r in results if r[0]]
    failed = [r for r in results if not r[0]]
    print(f"\n处理完成: 成功 {len(successful)} 个, 失败 {len(failed)} 个")

    if successful:
        should_delete = args.yes_delete
        if not should_delete:
            reply = input("输入 'y' 将成功提取的源视频移入回收站，其他键保留: ").strip().lower()
            should_delete = reply == "y"
        if should_delete:
            deleted, del_failed, _ = remove_source_videos(
                [Path(video_path) for _, video_path, _ in successful], recycle=True
            )
            print(f"源视频清理完成: 成功 {deleted} 个, 失败 {del_failed} 个")


if __name__ == "__main__":
    main()
