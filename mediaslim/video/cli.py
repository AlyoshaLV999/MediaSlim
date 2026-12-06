"""Backwards-compatible command-line interface."""
import argparse
import math
from pathlib import Path
from typing import Optional

from mediaslim.video.core import (
    VIDEO_PROFILES, DEFAULT_CRF, DEFAULT_PRESET, DEFAULT_OUTPUT_DIR,
    _PROFILES_EPILOG, collect_videos, parse_bitrate, resolve_encoder_preset, format_size,
    format_savings, ensure_tools, STUCK_TIMEOUT_SECONDS,
)
from mediaslim.video.process import transcode_video, print_result_summary
from mediaslim.video.archive import archive_transcoded_videos
from mediaslim.video.dialogs import ask_yes_no

def validate_args(args: argparse.Namespace) -> None:
    if args.crf < 0 or args.crf > 63:
        raise ValueError("crf 建议在 0-63 之间。")
    if not math.isfinite(args.min_save_ratio) or args.min_save_ratio < -1 or args.min_save_ratio > 1:
        raise ValueError("--min-save-ratio 应在 -1 到 1 之间。")
    if args.fps is not None and (not math.isfinite(args.fps) or args.fps <= 0 or args.fps > 240):
        raise ValueError("--fps 必须为正数且不大于 240。")
    if args.max_bitrate is not None:
        if parse_bitrate(args.max_bitrate) is None:
            raise ValueError(
                f"--max-bitrate 格式无效: {args.max_bitrate!r}，示例: 4M、4000k、1500"
            )
    resolve_encoder_preset(args.codec, args.preset)


def apply_profile_defaults(args: argparse.Namespace) -> None:
    """
    根据 ``--profile`` 和 CLI 显式参数，填充最终生效的
    crf / preset / fps / max_bitrate。

    优先级：CLI 显式提供 > profile 默认 > 模块默认。
    通过将 argparse 默认值设为 None 来区分“用户未指定”与“用户显式指定”。
    """
    profile = VIDEO_PROFILES.get(args.profile) if args.profile else None
    if profile is not None:
        if args.crf is None:
            args.crf = profile["crf"]
        if args.preset is None:
            args.preset = profile["preset"]
        if args.fps is None:
            args.fps = profile["fps"]
        if args.max_bitrate is None:
            args.max_bitrate = profile["max_bitrate"]

    if args.crf is None:
        args.crf = DEFAULT_CRF
    if args.preset is None:
        args.preset = DEFAULT_PRESET



def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="批量将视频转码为 H.265 或 AV1",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_PROFILES_EPILOG,
    )

    parser.add_argument(
        "--path",
        required=True,
        help="输入视频文件或文件夹路径",
    )
    parser.add_argument(
        "--SUB_DIR",
        action="store_true",
        help="输入为文件夹时递归处理子目录",
    )
    parser.add_argument(
        "--codec",
        choices=["h265", "av1"],
        default="h265",
        help="目标编码，默认 h265",
    )
    parser.add_argument(
        "--profile",
        choices=sorted(VIDEO_PROFILES.keys()),
        default=None,
        help=(
            "按视频类型套用推荐的 crf / preset / fps / max-bitrate；"
            "CLI 显式提供的参数会覆盖 profile 默认值。"
            "可用值见下方“推荐场景预设”"
        ),
    )
    parser.add_argument(
        "--crf",
        type=int,
        default=None,
        help=(
            "质量参数，数值越小质量越高、体积越大。"
            "h265 常用 24-30，AV1 常用 28-36；"
            f"未指定时由 --profile 或默认值 {DEFAULT_CRF} 决定"
        ),
    )
    parser.add_argument(
        "--preset",
        default=None,
        help=(
            "ffmpeg 编码预设，例如 fast、medium、slow；AV1 也接受 0–13；"
            f"未指定时由 --profile 或默认值 {DEFAULT_PRESET!r} 决定"
        ),
    )
    parser.add_argument(
        "--fps",
        type=float,
        default=None,
        help=(
            "输出帧率上限（可选）。例如 --fps 30 可把 60fps 内容降到 30fps，"
            "显著减小体积。若源帧率已不高于该值，会自动跳过降帧。"
            "与 --profile 同时使用时，本参数优先。"
        ),
    )
    parser.add_argument(
        "--max-bitrate",
        default=None,
        help=(
            "视频峰值码率上限（可选）。与 CRF 共同生效形成受限 CRF，"
            "适合高运动 / 高噪点内容防止体积失控。"
            "若源视频平均码率已不高于该上限，会自动跳过码率限制。"
            "示例：4M、6000k。与 --profile 同时使用时，本参数优先。"
        ),
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="临时输出目录，默认脚本同级 output",
    )
    parser.add_argument(
        "--efficient-action",
        choices=["ask", "skip", "force"],
        default="ask",
        help=(
            "源编码已是 HEVC/VP9/AV1 等高压缩效率格式时如何处理："
            "ask 询问、skip 跳过、force 强制转码"
        ),
    )
    parser.add_argument(
        "--min-save-ratio",
        type=float,
        default=0.03,
        help=(
            "转码后至少节省多少比例才标记为 success，"
            "默认 0.03 即 3%%；"
            "归档是否替换源文件始终按实际文件大小决定"
        ),
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="对确认问题自动回答 yes，适合无人值守；谨慎使用",
    )
    parser.add_argument(
        "--auto_archive",
        "--auto-archive",
        dest="auto_archive",
        action="store_true",
        help=(
            "每个视频转码完成并校验后立即执行归档；"
            "默认在整批转码结束后统一归档"
        ),
    )
    parser.add_argument(
        "--no-delete",
        action="store_true",
        help=(
            "不删除或覆盖任何原文件；"
            "压缩有效时将转码结果单独归档"
        ),
    )
    parser.add_argument(
        "--delete-broken",
        action="store_true",
        help=(
            "允许在最终确认后删除损坏/无法读取的视频，"
            "默认不删除"
        ),
    )

    return parser.parse_args()


def main() -> None:
    args = parse_args()
    apply_profile_defaults(args)
    validate_args(args)
    ensure_tools(args.codec)

    input_path = Path(args.path).expanduser().resolve()
    output_dir = args.output_dir.expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    videos = collect_videos(
        input_path,
        args.SUB_DIR,
        output_dir,
    )

    if not videos:
        print("没有找到可处理的视频文件。")
        return

    applied_extra: list[str] = []
    if args.profile:
        applied_extra.append(f"profile={args.profile}")
    if args.fps is not None:
        applied_extra.append(f"fps<={args.fps:g}")
    if args.max_bitrate is not None:
        applied_extra.append(f"maxrate={args.max_bitrate}")
    applied_text = f" | {', '.join(applied_extra)}" if applied_extra else ""

    print(
        f"待处理: {len(videos)} 个 | 目标编码: {args.codec} | "
        f"CRF: {args.crf} | preset: {args.preset}{applied_text} | "
        f"卡住判定: {STUCK_TIMEOUT_SECONDS} 秒无进度/文件变化"
    )
    if args.no_delete:
        print("源文件保护: 已启用（不会删除或覆盖原文件）")

    results = []

    try:
        for index, video_path in enumerate(
            videos,
            start=1,
        ):
            print(f"\n[{index}/{len(videos)}] {video_path.name}")

            result = transcode_video(
                video_path,
                args.codec,
                args.crf,
                args.preset,
                args.fps,
                args.max_bitrate,
                output_dir,
                args.efficient_action,
                args.yes,
                args.min_save_ratio,
            )

            if (
                args.auto_archive
                and result["status"]
                in {"success", "low_saving"}
            ):
                archive_transcoded_videos(
                    [result],
                    preserve_source=args.no_delete,
                )

            results.append(result)
            if args.auto_archive:
                print_result_summary(result)

    except KeyboardInterrupt:
        print(
            "\n用户取消。"
            "已完成的结果仍会进入汇总。"
        )

    if not args.auto_archive:
        archive_candidates = [
            item
            for item in results
            if item["status"]
            in {"success", "low_saving"}
        ]

        if archive_candidates:
            archive_transcoded_videos(
                archive_candidates,
                preserve_source=args.no_delete,
            )

        for result in results:
            print_result_summary(result)

    success_results = [
        item
        for item in results
        if item["status"] == "success"
    ]
    low_saving_results = [
        item
        for item in results
        if item["status"] == "low_saving"
    ]
    archive_error_results = [
        item
        for item in results
        if item["status"] == "archive_error"
    ]
    skipped_results = [
        item
        for item in results
        if item["status"] == "skipped"
    ]
    broken_results = [
        item
        for item in results
        if item["status"] == "broken"
    ]
    missing_results = [
        item
        for item in results
        if item["status"] == "missing"
    ]
    error_results = [
        item
        for item in results
        if item["status"] == "error"
    ]
    stuck_results = [
        item
        for item in results
        if item["status"] == "stuck"
    ]

    compressed_results = (
        success_results
        + low_saving_results
    )

    source_total = sum(
        item["source_size"]
        for item in compressed_results
    )
    output_total = sum(
        item["output_size"]
        for item in compressed_results
    )
    saved_size = (
        source_total
        - output_total
    )

    total_save_ratio = (
        saved_size / source_total if source_total else None
    )
    print("\n========== 处理完成 ==========")
    print(
        f"成功: {len(compressed_results)} | "
        f"跳过: {len(skipped_results)} | "
        f"失败: {len(error_results) + len(stuck_results) + len(broken_results) + len(missing_results) + len(archive_error_results)}"
    )
    print(
        f"总计前: {format_size(source_total)} | "
        f"总计后: {format_size(output_total)} | "
        f"总节省: {format_savings(source_total, output_total)}"
    )

    if stuck_results:
        print(
            "\n转码卡住被跳过的视频"
            f"（进度超过 {STUCK_TIMEOUT_SECONDS} 秒"
            "未变化，输出文件已删除）:"
        )

        for item in stuck_results:
            print(
                f"  {item['input']}  "
                f"原因: {item['message']}"
            )

    if archive_error_results:
        print(
            "\n归档失败的视频"
            "（为避免数据丢失，"
            "未继续主动删除相关文件）:"
        )

        for item in archive_error_results:
            print(
                f"  {item['input']} -> "
                f"{item['message']}"
            )

    if broken_results:
        print(
            "\n损坏/无法读取的视频"
            "（默认不删除）:"
        )

        for item in broken_results:
            print(f"  {item['input']}")

    if error_results:
        print("\n转码失败的视频:")

        for item in error_results:
            print(
                f"  {item['input']} -> "
                f"{item['message']}"
            )

    if args.no_delete:
        print(
            "\n已指定 --no-delete，"
            "不删除任何原文件。"
        )
        return

    if (
        not args.delete_broken
        or not broken_results
    ):
        print(
            "\n无需额外删除原文件。"
            "压缩有效的视频已在归档阶段安全替换，"
            "未变小的视频保留原文件。"
        )
        return

    deletable_broken = [
        item["input"]
        for item in broken_results
        if item["input"].exists()
    ]

    if not deletable_broken:
        print(
            "\n没有仍然存在且可删除的损坏视频。"
        )
        return

    print(
        "\n准备删除以下损坏/无法读取的原文件:"
    )

    for path in deletable_broken:
        print(path)

    if not ask_yes_no(
        "确认删除以上损坏文件？",
        default=False,
        assume_yes=args.yes,
    ):
        print("已取消删除。")
        return

    deleted_count = 0

    for path in deletable_broken:
        try:
            path.unlink()
            deleted_count += 1
            print(f"已删除: {path}")
        except OSError as error:
            print(
                f"删除失败: {path}，"
                f"原因: {error}"
            )

    print(
        f"\n删除完成，共删除 "
        f"{deleted_count} 个损坏文件。"
    )


