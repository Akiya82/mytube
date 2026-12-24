"""ffmpeg argument construction and the runner.

The boundary this module keeps is "build the argument list" versus "run
it" -- `build_remux_command`/`build_poster_command` are pure functions
over strings, unit-testable with no ffmpeg present, and `run_ffmpeg` is
responsible for starting the subprocess. Never interpolate a
path into a string command: every argument is its own list element, so a
source path containing a space, a quote or a semicolon still reaches
ffmpeg as exactly one argument.

Video is always `-c:v copy` in every branch this module builds -- the
compatibility gate in `mytube_media.compat` is what guarantees the
source is already H.264/High/<=4.2/yuv420p before this module ever runs,
so there is no video-encode branch here to guard. `-movflags +faststart`
is present in both remux branches without exception: without it the
`moov` atom sits at the end of the file and a player downloads the whole
thing before the first frame.

A note that belongs here because the next reader will otherwise "fix" it:
this project's other ffmpeg trap -- stating `-pix_fmt yuv420p` and
`-profile:v high -level` explicitly -- applies to the branch that
*encodes video*. This module never encodes video (it only ever copies the
video stream), so those arguments are deliberately absent here; what
guarantees an 8-bit yuv420p High-at-most-4.2 stream reaches this module at
all is the compatibility gate refusing anything else before either
command is built.
"""

import subprocess
from pathlib import Path
from threading import Thread
from time import monotonic

from mytube_media.compat import AudioPlan, stored_audio_codec
from mytube_media.runner import FfmpegFailureContext, FfmpegStage, FfmpegStderrCapture

# Roughly 96 kbit/s per audio channel, floored so a mono/stereo
# re-encode never drops below a sane minimum, capped so a source with an
# implausible channel count never asks ffmpeg for an absurd bitrate. The
# floor and the per-channel rate are both above the flat 192k placeholder
# that under-serves a 5.1 track -- see aac_bitrate_for.
AAC_KBPS_PER_CHANNEL = 96
AAC_MIN_KBPS = 128
AAC_MAX_KBPS = 640
# The rate HLS-Converter ships a 5.1 track at; AC-3's own ceiling.
AC3_KBPS = 640

POSTER_WIDTH = 640
# Ten percent of the duration, capped so a long film's poster is not
# pulled from deep in the runtime, with a fallback when duration is unknown
# (an unreadable/zero duration must never crash the extraction attempt).
POSTER_FRACTION = 0.1
POSTER_MAX_SECONDS = 60.0
POSTER_FALLBACK_SECONDS = 5.0
POSTER_SEARCH_SECONDS = 8.0


class RemuxError(Exception):
    """FFmpeg failed. Raw tool output is available to the report sanitizer."""

    def __init__(
        self,
        message: str,
        *,
        stderr_tail: str = "",
        context: FfmpegFailureContext | None = None,
    ):
        self.stderr_tail = stderr_tail
        self.context = context
        super().__init__(message)


def aac_bitrate_for(channels: int) -> int:
    """~96 kbit/s per channel, floored at 128k, capped at 640k. It
    preserves the channel count on purpose (no `-ac` downmix anywhere in
    this module), so the bitrate has to scale with it or a 5.1/7.1 track
    gets starved at the same flat rate a mono commentary track would get.
    """
    per_channel = max(channels, 1) * AAC_KBPS_PER_CHANNEL
    return max(AAC_MIN_KBPS, min(AAC_MAX_KBPS, per_channel))


def audio_encode_args(channels: int) -> list[str]:
    """`-c:a`/`-b:a` for a track re-encoded at this width -- the one
    place both the as-is and the transcode branch take them from. AC-3
    carries at most 5.1, so a wider track is folded to six channels here:
    the encoder's ceiling, not a downmix policy; nothing narrower is ever
    touched.
    """
    if stored_audio_codec(channels) == "ac3":
        args = ["-c:a", "ac3", "-b:a", f"{AC3_KBPS}k"]
        if channels > 6:
            args += ["-ac", "6"]
        return args
    return ["-c:a", "aac", "-b:a", f"{aac_bitrate_for(channels)}k"]


def audio_output_args(
    plan: AudioPlan | None, *, channels: int, reencode: bool
) -> list[str]:
    """Build the audio options for either processing path."""
    if plan is None:
        return audio_encode_args(channels) if reencode else ["-c:a", "copy"]
    if not plan.reencode:
        return ["-c:a", "copy"]
    args = ["-c:a", plan.codec, "-ar", "48000"]
    if plan.codec == "aac":
        args += ["-profile:a", "aac_low", "-b:a", f"{aac_bitrate_for(plan.channels)}k"]
    else:
        args += ["-b:a", f"{AC3_KBPS}k"]
    if plan.audio_filter:
        args += ["-af", plan.audio_filter]
    return args


def stream_layout_args(video_map: str, audio_map: str) -> list[str]:
    """Audio first, then video, and no chapter track -- the layout of every
    file this project stores.

    Measured against VRChat's player (Media Foundation) from a viewer in
    another country: on a ~6 Mbit/s file laid out video first with the
    source's chapters carried over as a `text` track, it reopened its range
    request about once a second, each reopen costing that viewer ~0.3 s, and
    playback stalled. The same streams audio first without chapters were
    fetched over one connection and played through.
    """
    return ["-map", audio_map, "-map", video_map, "-map_chapters", "-1"]


def build_remux_command(
    source,
    destination,
    *,
    audio_stream_index: int,
    reencode_audio: bool,
    channels: int,
    external_audio: str | None = None,
    audio_plan: AudioPlan | None = None,
) -> list[str]:
    """Video is always `-c:v copy`. Audio is `-c:a copy` when the source
    track already is what this project stores (`reencode_audio=False`)
    and `audio_encode_args(channels)` otherwise. No `-ac` argument is
    emitted for anything AC-3 can carry -- the channel count is preserved
    by omission, not by an explicit passthrough flag.

    `audio_stream_index` is mapped by its **absolute** ffprobe stream
    index (`0:{index}`), never a relative audio-track selector
    (`0:a:{n}`) -- the analyzer reports absolute indices, and the
    relative form would pick the wrong track on any file whose streams
    are not in the obvious video-then-audio order (only the
    selected track is ever muxed in).

    `external_audio`, when given, is a second input added right
    after the source: the audio map then points at that input's own first
    audio stream (`1:a:0`) instead of any stream on the source, and the
    track is always encoded with `audio_encode_args(channels)` --
    `channels` is then the *external* file's own probed channel count, not
    the source's, and `reencode_audio` plays no part, since an external
    file is never a candidate for a plain stream copy here. The video map
    and codec are untouched either way: the video stream is copied exactly
    as it is today, which is the whole reason the quick-copy path can
    carry a dub at all. No flag that ends the output at whichever stream
    finishes first is ever added -- measured against a real build (a 10s
    video, a 7s dub), that flag truncates the *video* down to the shorter
    dub, exactly backwards for a stream this module never touches; leaving
    it out is what makes the output carry the full video while the dub
    simply ends early (`tests/test_external_audio.py`). With no
    `external_audio`, the emitted argv is byte-identical to what this
    function produced before this parameter existed.
    """
    if external_audio:
        extra_input = ["-i", str(external_audio)]
        audio_map = "1:a:0"
    else:
        extra_input = []
        audio_map = f"0:{audio_stream_index}"
    return [
        "ffmpeg",
        "-y",
        "-i",
        str(source),
        *extra_input,
        *stream_layout_args("0:v:0", audio_map),
        "-c:v",
        "copy",
        *audio_output_args(
            audio_plan,
            channels=channels,
            reencode=bool(external_audio) or reencode_audio,
        ),
        "-movflags",
        "+faststart",
        str(destination),
    ]


def poster_timestamp(duration_seconds: float | None) -> float:
    """Ten percent of the duration, capped at sixty seconds -- far enough
    in to miss a black opening frame, not so far as to spoil anything. A
    five-second fallback covers an unknown or non-positive duration
    (`ffprobe` did not report one, or reported garbage) rather than
    crashing the extraction attempt.
    """
    if not duration_seconds or duration_seconds <= 0:
        return POSTER_FALLBACK_SECONDS
    return min(duration_seconds * POSTER_FRACTION, POSTER_MAX_SECONDS)


def build_poster_command(
    source, destination, *, at_seconds: float, skip_black: bool = False
) -> list[str]:
    """Seek with `-ss` *before* `-i` -- ffmpeg can then seek directly to
    the nearest keyframe instead of decoding every frame from the start,
    which matters on an eight-gigabyte source. Takes exactly one frame,
    scales to `POSTER_WIDTH` wide preserving aspect ratio, writes a JPEG
    (the destination's own extension picks the encoder).
    """
    filters = f"scale={POSTER_WIDTH}:-1"
    if skip_black:
        # Sample four frames per second. A frame needs visible detail in
        # its brightest tenth so small highlights do not win over a fade.
        filters = (
            f"fps=4,{filters},format=yuv420p,signalstats,"
            "metadata=mode=select:key=lavfi.signalstats.YHIGH:"
            "value=28:function=greater"
        )
    return [
        "ffmpeg",
        "-y",
        "-ss",
        str(at_seconds),
        *(["-t", str(POSTER_SEARCH_SECONDS)] if skip_black else []),
        "-i",
        str(source),
        "-map",
        "0:V:0",
        "-frames:v",
        "1",
        "-vf",
        filters,
        str(destination),
    ]


def extract_poster(
    source: Path, destination: Path, *, duration_seconds: float | None, timeout: float
) -> None:
    """Scan near the usual poster timestamp, then try a later bounded seek."""
    at_seconds = poster_timestamp(duration_seconds)
    positions = [at_seconds]
    later = min((duration_seconds or 0) / 4, POSTER_MAX_SECONDS)
    if later > at_seconds + POSTER_SEARCH_SECONDS:
        positions.append(later)

    deadline = monotonic() + timeout
    for position in positions:
        destination.unlink(missing_ok=True)
        try:
            run_ffmpeg(
                build_poster_command(
                    source, destination, at_seconds=position, skip_black=True
                ),
                timeout=timeout / 3,
                stage=FfmpegStage.POSTER,
            )
        except RemuxError:
            continue
        if destination.is_file() and destination.stat().st_size:
            return

    # Entirely dark clips and clips too short to sample still get the
    # same single-frame fallback as before.
    destination.unlink(missing_ok=True)
    run_ffmpeg(
        build_poster_command(source, destination, at_seconds=at_seconds),
        timeout=max(0.0, deadline - monotonic()),
        stage=FfmpegStage.POSTER,
    )


def run_ffmpeg(
    argv: list[str], *, timeout: float, stage: FfmpegStage = FfmpegStage.REMUX
) -> None:
    """Run FFmpeg with bounded stderr capture and discard unused stdout."""
    stderr = FfmpegStderrCapture()
    timed_out = False
    with subprocess.Popen(
        argv, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
    ) as process:
        assert process.stderr is not None
        pipe = process.stderr

        def drain_stderr() -> None:
            while chunk := pipe.read1(8192):
                stderr.feed(chunk)

        reader = Thread(target=drain_stderr)
        reader.start()
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            if process.returncode is None:
                process.kill()
                process.wait()
            reader.join()

    if timed_out or process.returncode != 0:
        message = (
            f"ffmpeg timed out after {timeout}s"
            if timed_out
            else f"ffmpeg exited {process.returncode}"
        )
        raise RemuxError(
            message,
            stderr_tail=stderr.last_lines(10),
            context=stderr.context(argv, stage),
        )
