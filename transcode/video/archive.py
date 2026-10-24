"""Validated-output archiving and source preservation."""
import errno
import logging
import os
import shutil
import tempfile
from pathlib import Path
from typing import Optional

from transcode.video.core import (
    VIDEO_EXTENSIONS, format_size, format_savings, unique_archive_path,
)

LOG = logging.getLogger(__name__)


def _publish_unoccupied(temporary: Path, target: Path) -> None:
    """Install a file exclusively, including when source and target are on separate disks."""
    try:
        os.link(temporary, target)
        return
    except OSError as error:
        if error.errno not in {errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS, errno.EXDEV}:
            raise
    identity: os.stat_result | None = None
    complete = False
    try:
        with target.open("xb") as destination:
            identity = os.fstat(destination.fileno())
            with temporary.open("rb") as source:
                shutil.copyfileobj(source, destination, length=1024 * 1024)
        complete = True
    finally:
        if not complete and identity is not None:
            try:
                current = target.stat()
                if (current.st_dev, current.st_ino) == (identity.st_dev, identity.st_ino):
                    target.unlink()
            except OSError:
                LOG.warning("Cannot remove incomplete output %s", target, exc_info=True)


def _source_is_unchanged(source: Path, identity: tuple[int, int, int, int] | None) -> bool:
    if identity is None:
        return True
    current = source.stat()
    return (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) == identity


def archive_transcoded_videos(results: list[dict], preserve_source: bool = False) -> list[dict]:
    """按实际压缩效果归档转码文件。

    - 输出文件不小于源文件：默认删除转码文件，保留源文件；
      preserve_source=True 时保留两者，输出留在临时输出目录中。
    - 输出文件更小：默认用转码结果替换源视频；若容器不同，
      则使用与输出封装格式相符的文件扩展名。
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

        if output_path == input_path:
            item["status"] = "archive_error"
            item["message"] = "归档失败：输出路径与源文件相同，未修改文件"
            continue

        output_extension = output_path.suffix.lower()
        if output_extension not in VIDEO_EXTENSIONS:
            item["status"] = "archive_error"
            item["message"] = f"归档失败：不支持的输出格式 {output_extension or '（无扩展名）'}"
            continue
        container = output_extension[1:]

        source_identity = item.get("source_identity")
        try:
            unchanged = _source_is_unchanged(input_path, source_identity)
            source_size = input_path.stat().st_size
            output_size = output_path.stat().st_size
        except OSError as error:
            item["status"] = "archive_error"
            item["message"] = f"读取归档文件失败，未修改文件：{error}"
            continue
        if not unchanged:
            item["status"] = "archive_error"
            item["message"] = "源文件在转码后发生变化，未归档；转码结果已保留"
            continue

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
            archive_target = unique_archive_path(input_path, container)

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

        if input_path.suffix.lower() == output_extension:
            # 在源文件所在盘创建私有副本，原子替换前仍保留原输出以便恢复。
            staged_path: Path | None = None
            try:
                descriptor, stage_name = tempfile.mkstemp(
                    prefix=f".{input_path.stem[:40]}-archive-", suffix=output_extension,
                    dir=input_path.parent,
                )
                os.close(descriptor)
                staged_path = Path(stage_name)
                shutil.copyfile(output_path, staged_path)
                if not _source_is_unchanged(input_path, source_identity):
                    raise RuntimeError("源文件在归档时发生变化")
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

                try:
                    output_path.unlink()
                except OSError as error:
                    item["message"] += f"；多余的转码文件删除失败：{error}"
                    LOG.warning("Cannot remove redundant video output %s: %s", output_path, error)
            except (OSError, RuntimeError) as error:
                item["status"] = "archive_error"
                item["output"] = output_path if output_path.exists() else None
                item["message"] = f"覆盖源文件失败，转码输出已保留: {error}"
            finally:
                if staged_path is not None:
                    staged_path.unlink(missing_ok=True)
            continue

        # 容器不同则以目标封装的扩展名替换源文件，避免扩展名与内容不符。
        archive_target = None
        try:
            for index in range(10001):
                suffix = "" if index == 0 else f"_transcoded{index if index > 1 else ''}"
                candidate = input_path.parent / f"{input_path.stem}{suffix}{output_extension}"
                try:
                    _publish_unoccupied(output_path, candidate)
                    archive_target = candidate
                    break
                except FileExistsError:
                    continue
            if archive_target is None:
                raise FileExistsError("源目录中同名文件过多，无法归档")
            if not _source_is_unchanged(input_path, source_identity):
                raise RuntimeError("源文件在归档时发生变化")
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

            try:
                output_path.unlink()
            except OSError as error:
                item["message"] += f"；多余的转码文件删除失败：{error}"
                LOG.warning("Cannot remove redundant video output %s: %s", output_path, error)
        except (OSError, RuntimeError) as error:
            if archive_target is not None and input_path.exists():
                try:
                    archive_target.unlink()
                except OSError:
                    LOG.warning("Cannot clean up failed archive %s", archive_target, exc_info=True)
            item["status"] = "archive_error"
            item["output"] = output_path if output_path.exists() else None
            item["archived_to"] = None
            item["message"] = f"替换源视频失败，转码输出已保留: {error}"

    return results


