"""Validated-output archiving and source preservation."""
import shutil
from pathlib import Path
from typing import Optional

from .core import format_size, format_savings, unique_archive_path

def archive_transcoded_videos(results: list[dict], preserve_source: bool = False) -> list[dict]:
    """按实际压缩效果归档转码文件。

    - 输出文件不小于源文件：默认删除转码文件，保留源文件；
      preserve_source=True 时保留两者，输出留在临时输出目录中。
    - 输出文件更小：默认用转码结果替换源视频；若源文件不是 MP4，
      则使用同名 MP4 作为替代文件，避免容器格式与扩展名不一致。
    - preserve_source=True 时不删除或覆盖源文件，而是将更小的转码结果
      归档到源目录中的独立文件；该模式用于 --no-delete。
    """
    for item in results:
        input_path: Path = item["input"]
        output_path: Optional[Path] = item["output"]

        if output_path is None or not output_path.exists():
            item["status"] = "archive_error"
            item["message"] = "归档失败：转码输出文件不存在"
            continue

        if not input_path.exists():
            item["status"] = "archive_error"
            item["message"] = "归档失败：源文件不存在，未修改转码输出"
            continue

        source_size = input_path.stat().st_size
        output_size = output_path.stat().st_size
        item["source_size"] = source_size
        item["output_size"] = output_size

        if output_size >= source_size:
            if preserve_source:
                item["status"] = "not_smaller"
                item["message"] = (
                    f"输出未变小：原始 {format_size(source_size)}, "
                    f"输出 {format_size(output_size)}；已保留源文件，"
                    f"转码结果保留在 {output_path}，未归档"
                )
                continue
            try:
                output_path.unlink()
                item["status"] = "not_smaller"
                item["output"] = None
                item["archived_to"] = None
                item["message"] = (
                    f"转码后未获得压缩收益：原始 {format_size(source_size)}, "
                    f"输出 {format_size(output_size)}；已删除转码文件并保留源文件"
                )
            except OSError as error:
                item["status"] = "archive_error"
                item["message"] = f"转码文件未变小，但删除转码文件失败: {error}"
            continue

        savings_text = format_savings(source_size, output_size)

        if preserve_source:
            archive_target = unique_archive_path(input_path)

            try:
                shutil.move(str(output_path), str(archive_target))
                item["output"] = archive_target
                item["archived_to"] = archive_target

                if item["status"] == "low_saving":
                    item["message"] = (
                        f"转码后节省 {savings_text}，虽低于 --min-save-ratio，"
                        f"但文件确实变小；因 --no-delete 已保留源文件并归档转码结果"
                    )
                else:
                    item["message"] = (
                        f"转码并校验成功，节省 {savings_text}；"
                        f"因 --no-delete 已保留源文件并归档转码结果"
                    )

            except OSError as error:
                item["status"] = "archive_error"
                item["message"] = f"归档失败，源文件保持不变: {error}"
            continue

        if input_path.suffix.lower() == ".mp4":
            # 先把转码文件移动到源目录中的临时文件，再原子替换源 MP4。
            # 这样即使 output_dir 位于其他文件系统，也不会直接跨盘 replace。
            staged_path = input_path.with_name(
                f".{input_path.name}.transcoded.tmp"
            )
            staged_index = 1

            while staged_path.exists():
                staged_path = input_path.with_name(
                    f".{input_path.name}.transcoded.{staged_index}.tmp"
                )
                staged_index += 1

            try:
                shutil.move(str(output_path), str(staged_path))
                staged_path.replace(input_path)

                item["output"] = input_path
                item["archived_to"] = input_path
                if item["status"] == "low_saving":
                    item["message"] = (
                        f"转码后节省 {savings_text}，虽低于 --min-save-ratio，"
                        "但文件确实变小；已覆盖源文件"
                    )
                else:
                    item["message"] = (
                        f"转码并校验成功，节省 {savings_text}；"
                        "已覆盖源文件"
                    )

            except OSError as error:
                # 尽量把暂存文件恢复到原输出位置，
                # 确保归档失败时不丢转码结果。
                recovery_path: Optional[Path] = None

                if staged_path.exists():
                    try:
                        shutil.move(str(staged_path), str(output_path))
                        recovery_path = output_path
                    except OSError:
                        recovery_path = staged_path
                elif output_path.exists():
                    recovery_path = output_path

                item["status"] = "archive_error"
                item["output"] = recovery_path
                item["message"] = (
                    f"覆盖源文件失败，源文件保持不变: {error}"
                )
            continue

        # 转码结果固定为 MP4。
        # 对于非 MP4 源文件，使用同名 MP4 接替原视频，
        # 避免把 MP4 容器内容写进 .mkv/.avi 等错误扩展名。
        preferred_target = input_path.with_suffix(".mp4")

        if preferred_target == output_path or not preferred_target.exists():
            archive_target = preferred_target
        else:
            archive_target = unique_archive_path(input_path)

        try:
            if output_path != archive_target:
                shutil.move(str(output_path), str(archive_target))

            input_path.unlink()

            item["output"] = archive_target
            item["archived_to"] = archive_target
            if item["status"] == "low_saving":
                item["message"] = (
                    f"转码后节省 {savings_text}，虽低于 --min-save-ratio，"
                    f"但文件确实变小；已由 {archive_target.name} 替换源视频"
                )
            else:
                item["message"] = (
                    f"转码并校验成功，节省 {savings_text}；"
                    f"已由 {archive_target.name} 替换源视频"
                )

        except OSError as error:
            current_output = (
                archive_target
                if archive_target.exists()
                else output_path
            )

            item["status"] = "archive_error"
            item["output"] = (
                current_output
                if current_output.exists()
                else None
            )
            item["archived_to"] = (
                archive_target
                if archive_target.exists()
                else None
            )
            item["message"] = (
                f"替换源视频失败，未主动删除现有文件: {error}"
            )

    return results


