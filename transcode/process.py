"""FFmpeg process execution, progress reporting, and single-video orchestration."""
import os
import queue
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional

from .core import (
    TranscodeStuck, STUCK_TIMEOUT_SECONDS, PROGRESS_POLL_INTERVAL_SECONDS,
    PROCESS_TERMINATE_GRACE_SECONDS, get_video_stream, get_codec_name,
    is_already_target, should_warn_efficiency, EFFICIENT_ACTION_TIMEOUT_SECONDS,
    get_audio_streams,
    parse_fps, resolve_effective_fps, resolve_effective_max_bitrate,
    unique_output_path, build_ffmpeg_command, get_duration, ffprobe_json,
    validate_output, format_size, format_savings,
)
from .dialogs import ask_yes_no
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

from .core import UserCancelled


ProgressCallback = Callable[[float | None, float, float, float], None]


@dataclass
class ProcessControl:
    """Thread-safe requests consumed by the FFmpeg runner, never by the UI thread."""

    pause_requested: threading.Event = field(default_factory=threading.Event)
    cancel_requested: threading.Event = field(default_factory=threading.Event)
    state_callback: Callable[[str], None] | None = None

    def pause(self) -> None:
        self.pause_requested.set()

    def resume(self) -> None:
        self.pause_requested.clear()

    def cancel(self) -> None:
        self.cancel_requested.set()
        self.pause_requested.clear()


def _suspend_process(process: subprocess.Popen, suspend: bool) -> None:
    """Pause the FFmpeg process group; Windows uses psutil's process API."""
    if os.name == "nt":
        try:
            import psutil
        except ImportError as error:
            raise RuntimeError("Windows 暂停功能需要安装 psutil") from error
        target = psutil.Process(process.pid)
        if suspend:
            target.suspend()
        else:
            target.resume()
    else:
        os.killpg(process.pid, signal.SIGSTOP if suspend else signal.SIGCONT)

def run_ffmpeg_with_progress(
    command: list[str],
    duration: Optional[float],
    progress_callback: ProgressCallback | None = None,
    control: ProcessControl | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run FFmpeg, report progress, and clean up on cancellation or stalls."""
    if control and control.cancel_requested.is_set():
        raise UserCancelled("任务已停止")
    output_path = Path(command[-1])
    process = subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
        start_new_session=(os.name != "nt"),
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
    )
    assert process.stdout is not None and process.stderr is not None
    line_queue: queue.Queue[str | None] = queue.Queue()
    stderr_tail: deque[str] = deque(maxlen=256)

    def read_stdout() -> None:
        try:
            for line in process.stdout:
                line_queue.put(line)
        finally:
            line_queue.put(None)

    def read_stderr() -> None:
        for line in process.stderr:
            stderr_tail.append(line)

    readers = [threading.Thread(target=read_stdout, daemon=True),
               threading.Thread(target=read_stderr, daemon=True)]
    for reader in readers:
        reader.start()

    progress_bar = None
    if progress_callback is None:
        try:
            from tqdm import tqdm
            progress_bar = tqdm(total=duration if duration and duration > 0 else None,
                                unit="视频秒", desc="转码进度", dynamic_ncols=True)
        except ImportError:
            pass
    last_time = 0.0
    started_at = time.monotonic()
    paused_seconds = 0.0
    pause_started_at: float | None = None
    last_output_size = -1
    last_activity_at = time.monotonic()
    suspended = False
    stuck = False
    cancelled = False
    try:
        while True:
            if control and control.cancel_requested.is_set():
                cancelled = True
                break
            if process.poll() is not None:
                break
            wants_pause = bool(control and control.pause_requested.is_set())
            if wants_pause != suspended:
                _suspend_process(process, wants_pause)
                suspended = wants_pause
                now = time.monotonic()
                if suspended:
                    pause_started_at = now
                elif pause_started_at is not None:
                    paused_seconds += now - pause_started_at
                    pause_started_at = None
                last_activity_at = time.monotonic()
                if control and control.state_callback:
                    control.state_callback("paused" if suspended else "running")
            if suspended:
                time.sleep(0.1)
                continue
            try:
                line = line_queue.get(timeout=0.2)
            except queue.Empty:
                line = ""
            if line:
                line = line.strip()
                if line.startswith("out_time_ms="):
                    try:
                        current_time = int(line.split("=", 1)[1]) / 1_000_000
                    except ValueError:
                        current_time = last_time
                    if current_time > last_time:
                        if progress_bar:
                            progress_bar.update(current_time - last_time)
                        last_time = current_time
                        last_activity_at = time.monotonic()
                        if progress_callback:
                            try:
                                output_bitrate = output_path.stat().st_size * 8 / current_time
                            except OSError:
                                output_bitrate = 0.0
                            progress_callback(min(100.0, current_time / duration * 100)
                                              if duration and duration > 0 else None,
                                              current_time,
                                              max(0.001, time.monotonic() - started_at - paused_seconds),
                                              output_bitrate)
                elif line == "progress=end" and progress_callback:
                    elapsed = max(0.001, time.monotonic() - started_at - paused_seconds)
                    media_time = duration or last_time
                    try:
                        output_bitrate = output_path.stat().st_size * 8 / media_time
                    except OSError:
                        output_bitrate = 0.0
                    progress_callback(100.0, media_time, elapsed, output_bitrate)
            try:
                output_size = output_path.stat().st_size
            except OSError:
                output_size = 0
            if output_size != last_output_size:
                last_output_size = output_size
                last_activity_at = time.monotonic()
            if time.monotonic() - last_activity_at >= STUCK_TIMEOUT_SECONDS:
                stuck = True
                break
    finally:
        if suspended and process.poll() is None:
            try:
                _suspend_process(process, False)
            except (OSError, RuntimeError) as error:
                # A failed resume must not leave a child process behind.
                if os.name == "nt":
                    process.kill()
        if process.poll() is None:
            _terminate_process(process)
        process.wait()
        for reader in readers:
            reader.join(timeout=2)
        process.stdout.close()
        process.stderr.close()
        if progress_bar:
            progress_bar.close()

    if cancelled:
        raise UserCancelled("任务已停止")
    if stuck:
        raise TranscodeStuck(f"转码进度 {STUCK_TIMEOUT_SECONDS} 秒内无变化，已强制终止。")
    return subprocess.CompletedProcess(command, process.returncode, "", "".join(stderr_tail))


def _terminate_process(process: subprocess.Popen) -> None:
    """先请求 ffmpeg 退出，超时后再强制终止，避免残留子进程。"""
    try:
        if os.name != "nt":
            os.killpg(process.pid, signal.SIGTERM)
        else:
            process.terminate()
        process.wait(timeout=PROCESS_TERMINATE_GRACE_SECONDS)
        return
    except (OSError, subprocess.TimeoutExpired):
        pass

    try:
        if os.name != "nt":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except OSError:
        pass
    try:
        process.wait(timeout=PROCESS_TERMINATE_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        pass


def make_result(status: str, input_path: Path, output_path: Optional[Path], message: str) -> dict:
    try:
        source_size = input_path.stat().st_size
    except OSError:
        source_size = 0
    try:
        output_size = output_path.stat().st_size if output_path else 0
    except OSError:
        output_size = 0
    return {
        "status": status,
        "input": input_path,
        "output": output_path,
        "message": message,
        "source_size": source_size,
        "output_size": output_size,
        "archived_to": None,
    }


def print_result_summary(result: dict) -> None:
    """以单行格式输出单个视频的核心转码结果。"""
    source_size = result.get("source_size", 0)
    output_size = result.get("output_size", 0)
    savings_text = format_savings(source_size, output_size)
    status = result.get("status", "unknown")
    status_text = {
        "success": "成功",
        "low_saving": "成功（节省不足阈值）",
        "not_smaller": "未归档（输出未变小）" if result.get("output") else "未采用（没有变小）",
        "skipped": "跳过",
        "stuck": "失败（疑似卡住）",
        "error": "失败",
        "broken": "失败（文件损坏或不可读）",
        "missing": "失败（文件不存在）",
        "archive_error": "失败（归档失败）",
        "cancelled": "已停止",
    }.get(status, status)
    after_text = format_size(output_size) if output_size else "-"
    print(
        f"[结果] {result['input'].name} | "
        f"前: {format_size(source_size)} | 后: {after_text} | "
        f"节省: {savings_text} | 状态: {status_text}"
    )
    if status not in {"success", "low_saving"} and result.get("message"):
        print(f"       说明: {result['message']}")

def transcode_video(
    input_path: Path,
    codec: str,
    crf: int,
    preset: str,
    fps: Optional[float],
    max_bitrate: Optional[str],
    output_dir: Path,
    efficient_action: str,
    assume_yes: bool,
    min_save_ratio: float,
    progress_callback: ProgressCallback | None = None,
    control: ProcessControl | None = None,
    encoder: str | None = None,
    checkpoint_id: str | None = None,
) -> dict:
    """Probe, encode and validate a video; desktop tasks can retain segment checkpoints."""
    if control and control.cancel_requested.is_set():
        return make_result("cancelled", input_path, None, "任务已停止")
    if not input_path.exists():
        return make_result("missing", input_path, None, "文件不存在")
    if input_path.stat().st_size == 0:
        return make_result("broken", input_path, None, "文件大小为 0，跳过")

    source_info = ffprobe_json(input_path)
    if control and control.cancel_requested.is_set():
        return make_result("cancelled", input_path, None, "任务已停止")
    if source_info is None or get_video_stream(source_info) is None:
        return make_result("broken", input_path, None, "ffprobe 无法读取视频信息")

    source_codec = get_codec_name(source_info)

    # 仅当编码、帧率、码率等所有目标条件都已满足时才跳过。
    # 例如源为 HEVC 60fps 10Mbps，目标为 HEVC 24fps 4Mbps，
    # 虽然编码相同，但帧率和码率均未达标，仍应提交转码队列。
    already_target, skip_reason = is_already_target(
        source_info, input_path, codec, fps, max_bitrate
    )
    if already_target:
        return make_result("skipped", input_path, None, skip_reason)

    if should_warn_efficiency(source_codec, codec):
        message = (
            f"源编码 {source_codec} 已经属于同级或更高压缩效率编码，"
            f"继续转为 {codec} 可能更慢、画质二次损失，且不一定更小。"
        )
        if efficient_action == "skip":
            return make_result("skipped", input_path, None, message)
        if efficient_action == "ask":
            print(f"提示: {message}")
            if not ask_yes_no(
                "是否仍然转换这个视频？",
                default=False,
                assume_yes=assume_yes,
                timeout=EFFICIENT_ACTION_TIMEOUT_SECONDS,
            ):
                return make_result("skipped", input_path, None, "用户选择跳过高压缩效率源视频")

    # 计算实际生效的帧率：源帧率更低时自动跳过降帧，避免向上插帧浪费体积。
    source_video_stream = get_video_stream(source_info) or {}
    source_fps = parse_fps(source_video_stream.get("avg_frame_rate", ""))
    effective_fps = resolve_effective_fps(source_fps, fps)
    effective_max_bitrate = resolve_effective_max_bitrate(
        source_info,
        input_path,
        max_bitrate,
    )

    if checkpoint_id is not None:
        from .resume import checkpoint_directory
        output_path = checkpoint_directory("video", checkpoint_id) / "joined.mp4"
    else:
        output_path = unique_output_path(input_path, output_dir)
    command = build_ffmpeg_command(
        input_path,
        output_path,
        codec,
        crf,
        preset,
        fps=effective_fps,
        max_bitrate=effective_max_bitrate,
        encoder=encoder,
    )

    extras: list[str] = []
    if effective_fps is not None:
        extras.append(f"fps={effective_fps:g}（源 {source_fps:g}）" if source_fps else f"fps={effective_fps:g}")
    if effective_max_bitrate is not None:
        extras.append(f"maxrate={effective_max_bitrate}")
    elif max_bitrate is not None:
        extras.append(f"maxrate={max_bitrate} 已跳过（源码率不高于上限）")
    extra_text = f" | {', '.join(extras)}" if extras else ""
    print(f"\n正在转换 [{input_path.name}]{extra_text}")

    try:
        if checkpoint_id is None:
            result = run_ffmpeg_with_progress(
                command, get_duration(source_info), progress_callback, control
            )
        else:
            from .resume import run_segmented
            source_stat = input_path.stat()
            options = {
                "codec": codec, "encoder": encoder, "crf": crf, "preset": preset,
                "fps": effective_fps, "max_bitrate": effective_max_bitrate,
                "source_identity": [source_stat.st_dev, source_stat.st_ino,
                                    source_stat.st_size, source_stat.st_mtime_ns],
            }

            def segment_command(start: float, length: float, destination: Path,
                                *, accurate: bool = False) -> list[str]:
                args = build_ffmpeg_command(
                    input_path, destination, codec, crf, preset, effective_fps,
                    effective_max_bitrate, encoder,
                )
                mapping = args.index("-map")
                args[mapping:mapping + 2] = ["-map", "0:v", "-map", "0:a?"]
                position = args.index("-i")
                if accurate:
                    args[position + 2:position + 2] = ["-ss", f"{start:.6f}", "-t", f"{length:.6f}"]
                else:
                    # Fast input seeking needs normalized timestamps for video;
                    # copied audio can otherwise begin at a different offset.
                    args[1:1] = ["-copyts", "-start_at_zero"]
                    position = args.index("-i")
                    args[position:position] = ["-ss", f"{start:.6f}"]
                    args[position + 4:position + 4] = ["-t", f"{length:.6f}"]
                if "-vf" in args:
                    filter_position = args.index("-vf") + 1
                    args[filter_position] = "setpts=PTS-STARTPTS," + args[filter_position]
                else:
                    args[args.index("-c:a"):args.index("-c:a")] = ["-vf", "setpts=PTS-STARTPTS"]
                return args

            def valid_segment(path: Path, length: float) -> bool:
                segment_info = ffprobe_json(path)
                segment_duration = get_duration(segment_info) if segment_info else None
                return bool(segment_info and get_video_stream(segment_info)
                            and len(get_audio_streams(segment_info)) == len(get_audio_streams(source_info))
                            and segment_duration is not None and abs(segment_duration - length) <= 1)

            run_segmented("video", checkpoint_id, input_path, options,
                          get_duration(source_info) or 0, segment_command,
                          output_path, progress_callback, control,
                          verify_segment=valid_segment,
                          fallback_command=lambda start, length, destination: segment_command(
                              start, length, destination, accurate=True),
                          )
            result = subprocess.CompletedProcess(command, 0, "", "")
    except UserCancelled as exc:
        output_path.unlink(missing_ok=True)
        return make_result("cancelled", input_path, None, str(exc))
    except (OSError, RuntimeError) as exc:
        output_path.unlink(missing_ok=True)
        return make_result("error", input_path, None, f"无法运行转码进程：{exc}")
    except TranscodeStuck as exc:
        # 清理未完成的输出文件
        output_path.unlink(missing_ok=True)
        return make_result(
            "stuck",
            input_path,
            None,
            str(exc),
        )

    if result.returncode != 0:
        output_path.unlink(missing_ok=True)
        return make_result("error", input_path, None, result.stderr.strip()[-2000:] or "ffmpeg 执行失败")

    output_info = ffprobe_json(output_path)
    if output_info is None:
        return make_result("error", input_path, None if checkpoint_id else output_path,
                           "输出文件无法被 ffprobe 读取")

    valid, validation_errors = validate_output(
        source_info,
        output_info,
        expected_fps=effective_fps,
    )
    if not valid:
        return make_result("error", input_path, None if checkpoint_id else output_path,
                           "；".join(validation_errors))

    source_size = input_path.stat().st_size
    output_size = output_path.stat().st_size
    if output_size <= 0:
        output_path.unlink(missing_ok=True)
        return make_result("error", input_path, None, "输出文件大小为 0，已删除")

    save_ratio = (source_size - output_size) / source_size if source_size else 0
    if save_ratio < min_save_ratio:
        msg = (
            f"输出没有达到最小节省比例 {min_save_ratio:.0%}: "
            f"原始 {format_size(source_size)}, 输出 {format_size(output_size)}, "
            f"节省 {format_savings(source_size, output_size)}。"
            "保留输出，但默认不建议删除原文件。"
        )
        if checkpoint_id is not None:
            output_path = _publish_checkpoint_video(input_path, output_dir, output_path)
        result_item = make_result("low_saving", input_path, output_path, msg)
        result_item["source_size"] = source_size
        result_item["output_size"] = output_size
        return result_item

    if checkpoint_id is not None:
        output_path = _publish_checkpoint_video(input_path, output_dir, output_path)
    result_item = make_result("success", input_path, output_path, "转码并校验成功")
    result_item["source_size"] = source_size
    result_item["output_size"] = output_size
    return result_item


def _publish_checkpoint_video(source: Path, output_dir: Path, joined: Path) -> Path:
    """Publish a validated checkpoint without overwriting another task's output."""
    from .archive import _publish_unoccupied
    for _ in range(10001):
        target = unique_output_path(source, output_dir)
        try:
            _publish_unoccupied(joined, target)
            return target
        except FileExistsError:
            continue
    raise FileExistsError("输出目录中同名文件过多，无法分配输出路径")
