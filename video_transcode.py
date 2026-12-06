"""Desktop entry point and compatibility exports for the original CLI module."""
import sys

from mediaslim.video.archive import archive_transcoded_videos
from mediaslim.video.cli import apply_profile_defaults, main, parse_args, validate_args
from mediaslim.video.core import (
    CODEC_EFFICIENCY_RANK,
    DEFAULT_CRF,
    DEFAULT_OUTPUT_DIR,
    DEFAULT_PRESET,
    EFFICIENT_ACTION_TIMEOUT_SECONDS,
    PROCESS_TERMINATE_GRACE_SECONDS,
    PROGRESS_POLL_INTERVAL_SECONDS,
    PROJECT_ROOT,
    STUCK_TIMEOUT_SECONDS,
    TARGET_CODEC_ALIASES,
    TARGET_ENCODER,
    VIDEO_EXTENSIONS,
    VIDEO_PROFILES,
    TranscodeStuck,
    UserCancelled,
    build_ffmpeg_command,
    codec_rank,
    collect_videos,
    command_exists,
    double_bitrate,
    ensure_tools,
    ffprobe_json,
    format_media_speed,
    format_savings,
    format_size,
    get_audio_streams,
    get_codec_name,
    get_duration,
    get_source_video_bitrate,
    get_subtitle_streams,
    get_video_stream,
    is_already_target,
    is_target_codec,
    nearly_equal,
    parse_bitrate,
    parse_fps,
    resolve_effective_fps,
    resolve_effective_max_bitrate,
    resolve_encoder_preset,
    run_command,
    should_warn_efficiency,
    target_rank,
    unique_archive_path,
    unique_output_path,
    validate_output,
)
from mediaslim.video.dialogs import ask_yes_no
from mediaslim.video.process import (
    make_result,
    print_result_summary,
    run_ffmpeg_with_progress,
    transcode_video,
)

if __name__ == "__main__":
    if len(sys.argv) == 1:
        from mediaslim.ui.main_window import main
    main()
