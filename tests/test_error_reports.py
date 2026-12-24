import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from orchestrator.error_reports import (
    MAX_REPORT_BYTES,
    ErrorStage,
    ReportScreen,
    SafeErrorReport,
    build_report,
)

_OBSERVED_AT = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)


def _failure(*, argv=(), stderr_head="", stderr_tail="", stderr_omitted=False):
    return SimpleNamespace(
        argv=argv,
        stderr_head=stderr_head,
        stderr_tail=stderr_tail,
        stderr_omitted=stderr_omitted,
        argv_omitted=False,
    )


def _report(**kwargs):
    return build_report(
        reason_key="failed.reason.gpu_out_of_memory",
        stage=ErrorStage.CONVERSION,
        occurred_at=_OBSERVED_AT,
        **kwargs,
    )


def test_report_preserves_confirmed_filenames_and_safe_options():
    raw = _failure(
        argv=(
            "/usr/local/bin/ffmpeg",
            "-i",
            "/private files/Сцена 01.mkv",
            "-c:v",
            "h264_nvenc",
            "-map",
            "0:v:0?",
            "-b:v",
            "1400k",
            "C:\\private files\\Result.mp4",
        ),
        stderr_head="Input #0, matroska, from '/private files/Сцена 01.mkv':\n",
        stderr_tail="conversion error",
    )
    report = _report(
        ffmpeg=raw,
        source_basename="Сцена 01.mkv",
        destination_basename="Result.mp4",
        converter_alias="gpu-primary",
        attempt=3,
    )

    text = report.render()
    assert "Сцена 01.mkv" in text
    assert "Result.mp4" in text
    assert "h264_nvenc" in text
    assert "0:v:0?" in text
    assert "1400k" in text
    assert "gpu-primary" in text
    assert "Attempt · 3" in text
    assert "2026-12-24T12:00:00+00:00" in text
    assert "conversion error" in text
    assert "private" not in text
    assert (
        SafeErrorReport.from_payload(json.loads(json.dumps(report.to_payload())))
        == report
    )


def test_report_filters_paths_authorities_tokens_and_multiline_keys_before_persistence():
    raw = _failure(
        argv=(
            "ffmpeg",
            "-i",
            "https://viewer.dev/in.mp4?token=TOKEN_CANARY",
            "-headers",
            "Authorization: Bearer AUTH_ARG_CANARY",
            "-vf",
            "subtitles=/share/ARG_PATH_CANARY.ass",
            "-c:v",
            "h264_nvenc",
            "relative/OUTPUT_PATH_CANARY.mp4",
        ),
        stderr_head=(
            "from '/share/HOME_PATH_CANARY/a.srt'\n"
            "Open rel/RELATIVE_CANARY/file.mkv\n"
            "404 https://storage.dev/object?X-Amz-Signature=SIGNED_CANARY\n"
            "visitor 192.0.2.11 and [2001:db8::11] via test.internal\n"
            "visitor [::ffff:192.0.2.111]:443 via storage.example:9000 and closed.example.\n"
            "unexpected user:AUTH_USERINFO_CANARY@storage.example\n"
            "relative source %252Fshare%252FENCODED_PATH_CANARY.mkv\n"
            "Authorization: Basic AUTH_LINE_CANARY\n"
            "  continued AUTH_CONTINUATION_CANARY\n"
            "-----BEGIN PRIVATE KEY-----\nPRIVATE_BODY_CANARY\n"
        ),
        stderr_tail=(
            "-----END PRIVATE KEY-----\n"
            "secret_access_key = STORAGE_KEY_CANARY\n"
            "password_file=PASSWORD_FILE_CANARY\n"
            "process options: --token ARG_TOKEN_CANARY\n"
            "options: user=USER_CANARY pass=PASS_CANARY\n"
            "final error <script>\u202edetails\x00"
        ),
    )
    report = _report(
        ffmpeg=raw,
        converter_alias="worker.internal",
        source_basename="viewer.192.0.2.11.mp4",
    )
    stored = json.dumps(report.to_payload(), ensure_ascii=False)
    assert "CANARY" not in stored
    for token in (
        "192.0.2.11",
        "2001:db8::11",
        "storage.dev",
        "test.internal",
        "storage.example",
        "closed.example",
        "worker.internal",
        "<script>",
        "\u202e",
        "\\u0000",
    ):
        assert token not in stored
    assert "final error" in report.render()
    assert report.converter_alias is None


@pytest.mark.parametrize("locale", ["en", "ru"])
def test_report_caps_utf8_keeps_both_edges_and_adds_only_screen_footer(locale):
    report = _report(
        ffmpeg=_failure(
            argv=("ffmpeg", "-c:v", "copy"),
            stderr_head="input header\n"
            + "漢 " * 4000
            + "\npartial key fragment HEAD_CANARY",
            stderr_tail="partial credential TAIL_CANARY\n"
            + "字 " * 4000
            + "\nlast failure",
            stderr_omitted=True,
        )
    )
    body = report.render(locale)
    assert "input header" in body
    assert "last failure" in body
    assert "CANARY" not in body
    assert (
        "Some output omitted" if locale == "en" else "Часть вывода пропущена"
    ) in body
    for screen in ReportScreen:
        copied = report.render(locale, screen=screen)
        assert copied.rsplit("\n", 1)[0] == body
        assert len(copied.encode("utf-8")) <= MAX_REPORT_BYTES


def test_report_without_tool_context_cannot_echo_unrecognized_reason_or_alias():
    report = build_report(
        reason_key="failed.reason.private_hostname",
        stage=ErrorStage.INTERFACE,
        occurred_at=_OBSERVED_AT,
        converter_alias="_invalid_",
    )
    assert report.reason_key == "failed.reason.unknown"
    assert report.converter_alias is None
    assert not report.command
    assert "private_hostname" not in report.render()
