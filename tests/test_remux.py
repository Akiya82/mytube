"""FFmpeg argument construction and subprocess failure capture."""

import sys

import pytest

from mytube_media.remux import (
    RemuxError,
    aac_bitrate_for,
    build_poster_command,
    build_remux_command,
    poster_timestamp,
    run_ffmpeg,
)

VIDEO_ENCODER_PATTERN = ("libx264", "h264_nvenc", "hevc")


def _copy_audio_cmd():
    return build_remux_command(
        "/share/movie.mkv",
        "/work/out.mp4",
        audio_stream_index=1,
        reencode_audio=False,
        channels=2,
    )


def _reencode_audio_cmd():
    return build_remux_command(
        "/share/movie.mkv",
        "/work/out.mp4",
        audio_stream_index=2,
        reencode_audio=True,
        channels=6,
    )


@pytest.mark.parametrize("cmd_factory", [_copy_audio_cmd, _reencode_audio_cmd])
def test_faststart_present_in_both_branches(cmd_factory):
    assert "+faststart" in cmd_factory()


@pytest.mark.parametrize("cmd_factory", [_copy_audio_cmd, _reencode_audio_cmd])
def test_video_always_copy_never_an_encoder(cmd_factory):
    cmd = cmd_factory()
    idx = cmd.index("-c:v")
    assert cmd[idx + 1] == "copy"
    for arg in cmd:
        for encoder in VIDEO_ENCODER_PATTERN:
            assert encoder not in arg


@pytest.mark.parametrize("cmd_factory", [_copy_audio_cmd, _reencode_audio_cmd])
def test_no_channel_count_argument_in_either_branch(cmd_factory):
    assert "-ac" not in cmd_factory()


def test_copy_branch_uses_c_a_copy():
    cmd = _copy_audio_cmd()
    idx = cmd.index("-c:a")
    assert cmd[idx + 1] == "copy"


def test_reencode_branch_ships_a_5_1_track_as_ac3():
    """AVPro inside VRChat refused a 5.1 AAC track on a real film; the
    same author's HLS-Converter ships 5.1 as AC-3 at 640k, and that
    plays.
    """
    cmd = _reencode_audio_cmd()
    idx = cmd.index("-c:a")
    assert cmd[idx + 1] == "ac3"
    assert cmd[cmd.index("-b:a") + 1] == "640k"
    assert "-ac" not in cmd


def test_reencode_branch_ships_a_stereo_track_as_aac_with_the_scaled_bitrate():
    cmd = build_remux_command(
        "/share/movie.mkv",
        "/work/out.mp4",
        audio_stream_index=2,
        reencode_audio=True,
        channels=2,
    )
    idx = cmd.index("-c:a")
    assert cmd[idx + 1] == "aac"
    assert f"{aac_bitrate_for(2)}k" in cmd


def test_a_track_wider_than_ac3_carries_is_folded_to_5_1():
    from mytube_media.remux import audio_encode_args

    args = audio_encode_args(8)
    assert args[:4] == ["-c:a", "ac3", "-b:a", "640k"]
    assert args[args.index("-ac") + 1] == "6"
    assert "-ac" not in audio_encode_args(6)
    assert "-ac" not in audio_encode_args(2)


def test_maps_video_stream_zero_and_the_absolute_audio_index():
    cmd = build_remux_command(
        "/share/movie.mkv",
        "/work/out.mp4",
        audio_stream_index=3,
        reencode_audio=False,
        channels=2,
    )
    assert "0:v:0" in cmd
    assert "0:3" in cmd
    # exactly one -map for video and one for audio
    assert cmd.count("-map") == 2


def test_no_external_audio_argv_is_unchanged_from_before_the_parameter_existed():
    """`external_audio` defaulting to `None` must not perturb a single
    argument of either branch this module already had -- the whole point
    of adding a keyword-only parameter with a falsy default.
    """
    with_explicit_none = build_remux_command(
        "/share/movie.mkv",
        "/work/out.mp4",
        audio_stream_index=1,
        reencode_audio=False,
        channels=2,
        external_audio=None,
    )
    assert with_explicit_none == _copy_audio_cmd()
    assert with_explicit_none.count("-i") == 1


def test_source_path_with_special_characters_is_one_argument():
    dangerous = '/share/it\'s "weird"; rm -rf.mkv'
    cmd = build_remux_command(
        dangerous,
        "/work/out.mp4",
        audio_stream_index=0,
        reencode_audio=False,
        channels=2,
    )
    assert dangerous in cmd
    assert cmd.count(dangerous) == 1


def test_aac_bitrate_scales_with_channel_count():
    stereo = aac_bitrate_for(2)
    surround = aac_bitrate_for(6)
    seven_one = aac_bitrate_for(8)
    assert len({stereo, surround, seven_one}) == 3
    # an early placeholder was a flat 192k -- the 5.1 value
    # must sit above it, not merely differ from it.
    assert surround > 192


def test_aac_bitrate_has_a_floor():
    assert aac_bitrate_for(0) >= 128
    assert aac_bitrate_for(1) >= 128


def test_build_poster_command_seeks_before_input():
    cmd = build_poster_command("/share/movie.mkv", "/work/poster.jpg", at_seconds=12.5)
    assert cmd.index("-ss") < cmd.index("-i")
    assert "12.5" in cmd
    assert "-frames:v" in cmd
    assert cmd[cmd.index("-frames:v") + 1] == "1"


def test_poster_timestamp_ten_percent_capped_at_sixty():
    assert poster_timestamp(100) == pytest.approx(10.0)
    assert poster_timestamp(10_000) == 60.0


def test_poster_timestamp_fallback_when_duration_unknown():
    assert poster_timestamp(None) == 5.0
    assert poster_timestamp(0) == 5.0


def test_no_shell_true_in_module():
    import inspect

    from mytube_media import remux as remux_module

    source = inspect.getsource(remux_module)
    assert "shell=True" not in source


def test_run_ffmpeg_captures_bounded_stderr_and_actual_arguments():
    program = (
        "import sys; sys.stderr.buffer.write("
        "('input header\\n' + '中' * 30_000 + '\\nlast error\\n').encode()); sys.exit(1)"
    )
    argv = [sys.executable, "-c", program, "two words"]
    with pytest.raises(RemuxError) as failed:
        run_ffmpeg(argv, timeout=5)

    report = failed.value.context
    assert report.argv == tuple(argv)
    assert report.stderr_head.startswith("input header\n")
    assert report.stderr_tail.endswith("\nlast error\n")
    assert report.stderr_omitted
    assert len(report.stderr_head.encode()) <= 8192
    assert len(report.stderr_tail.encode()) <= 8192
    assert "last error" not in str(failed.value)


def test_run_ffmpeg_raises_remux_error_on_timeout():
    argv = [sys.executable, "-c", "import time; time.sleep(20)"]
    with pytest.raises(RemuxError, match="timed out") as failed:
        run_ffmpeg(argv, timeout=0.1)
    assert failed.value.context.argv == tuple(argv)


def test_run_ffmpeg_succeeds_silently_on_zero_exit():
    run_ffmpeg([sys.executable, "-c", "print('done')"], timeout=5)


def test_explicit_copy_supports_the_selected_external_track():
    from mytube_media.compat import AudioTrack, plan_audio

    track = AudioTrack(0, "aac", 6, None, None, 48000, "5.1", profile="LC")
    command = build_remux_command(
        "source.mp4",
        "out.mp4",
        audio_stream_index=0,
        channels=6,
        reencode_audio=True,
        external_audio="dub.m4a",
        audio_plan=plan_audio("copy", track),
    )
    assert command[command.index("-map") + 1] == "1:a:0"
    assert command[command.index("-c:a") + 1] == "copy"
    assert "-af" not in command
