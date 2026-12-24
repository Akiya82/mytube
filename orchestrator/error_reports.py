"""Build the versioned report shared by the Library, journal and error page."""

import re
import shlex
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from typing import TYPE_CHECKING
from urllib.parse import unquote

if TYPE_CHECKING:
    from mytube_media.runner import FfmpegFailureContext

MAX_REPORT_BYTES = 16 * 1024
_ARGUMENT_BYTES = 4 * 1024
_STDERR_EDGE_BYTES = 5 * 1024
_VERSION = 1
_REDACTED = "[redacted]"
_FALLBACK_REASON = "failed.reason.unknown"
_ALIAS = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,30}[A-Za-z0-9])?")
_MEDIA_FILE = re.compile(
    r"[^\n\r\x00<>/\\]{1,240}\.(?:mkv|mp4|mov|avi|m4v|webm|mpg|mpeg|"
    r"m2ts|ts|ass|ssa|srt|vtt|sup|ttf|otf|jpg|jpeg|png|m3u8|aac|ac3|flac|wav|"
    r"mka|hevc|h264|opus|dts|eac3|mp3|m4a|wmv|vob|flv|og[gv])",
    re.IGNORECASE,
)
_URL = re.compile(r"(?i)(?:\b[a-z][a-z0-9+.-]*://|\bwww\.)[^\s'\x22<>]+")
_PATH = re.compile(
    r"(?i)(?:file:|[a-z]:[\\/]|\\\\|(?:\.{1,2}|~)?[\\/]|"
    r"(?<![\w/])[\w.-]+[\\/])[^\n'\x22<>;:,()\[\]]*"
)
_NETWORK = re.compile(
    r"(?ix)(?<![\w.:-])(?:"
    r"\[?(?:[a-f0-9]{0,4}:){2,}"
    r"(?:(?:\d{1,3}\.){3}\d{1,3}|[a-f0-9]{0,4})(?:%[\w.-]+)?"
    r"(?:\](?::\d+)?)?|"
    r"(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?|"
    r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z][a-z0-9-]{1,62}\.?(?::\d+)?"
    r")(?![\w.:-])"
)
_USERINFO = re.compile(r"[^\s'\x22<>:@]+:[^\s'\x22<>@]+@[^\s'\x22<>]+")
_SENSITIVE = re.compile(
    r"(?ix)(?:\b(?:bearer|basic|authorization|cookie|set-cookie|"
    r"credential(?:s)?|password(?:[-_ ]?file)?|passwd|secret|signature|api[-_ ]?key|"
    r"(?:secret[-_ ]?)?(?:access|private|session|secret)[-_ ]?(?:key(?:[-_ ]?id)?|token)|auth[-_ ]?token|"
    r"mytube[-_a-z0-9]*(?:key|secret|token)|x-amz[-_a-z0-9]*|"
    r"aws[-_a-z0-9]*(?:key|secret|token))\b|"
    r"\b(?:auth|key|pass|sig|token|user|username)\s*[:=]|"
    r"(?<![\w-])--?(?:auth|key|pass|token|user|username)\b|"
    r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b)"
)
_SIGNED_FRAGMENT = re.compile(r"[?&][\w%.-]+=[^ \t]*")
_ENCODED_BYTE = re.compile(r"%[a-f0-9]{2}", re.I)
_OPAQUE = re.compile(r"[A-Za-z0-9_+=-]{32,}")
_EDITION_OUTPUT = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}\.mp4")
_MARKUP = re.compile(r"<[^>]*>")
_BEGIN_SECRET = re.compile(r"-{2,}\s*BEGIN\b.*(?:KEY|TOKEN|SECRET|CERTIFICATE)", re.I)
_END_SECRET = re.compile(r"-{2,}\s*END\b.*(?:KEY|TOKEN|SECRET|CERTIFICATE)", re.I)
_QUOTED = re.compile(r"""(?P<quote>['"])(?P<value>.*?)(?P=quote)""")

_FLAGS = frozenset(
    {
        "-an",
        "-copyts",
        "-hide_banner",
        "-nostats",
        "-nostdin",
        "-sn",
        "-vn",
        "-y",
    }
)
_VALUE_OPTIONS = frozenset(
    {
        "ac",
        "af",
        "ar",
        "b",
        "bf",
        "bufsize",
        "c",
        "codec",
        "crf",
        "f",
        "filter_complex",
        "fps_mode",
        "frames",
        "g",
        "hwaccel",
        "keyint_min",
        "level",
        "loglevel",
        "map",
        "map_chapters",
        "map_metadata",
        "maxrate",
        "movflags",
        "pix_fmt",
        "preset",
        "profile",
        "progress",
        "qp",
        "rc",
        "r",
        "ss",
        "t",
        "threads",
        "tune",
        "v",
        "vf",
    }
)
_OPTION = re.compile(r"-([a-z][a-z0-9_]*)(?::[avsdt](?::\d+)?)?")
_OPTION_VALUE = re.compile(r"[A-Za-z0-9_+:.,=?!\[\]()* -]{1,512}")


class ErrorStage(StrEnum):
    ADD = "add"
    WORKER = "worker"
    CONVERSION = "conversion"
    REMUX = "remux"
    POSTER = "poster"
    LEASE_EXHAUSTION = "lease_exhaustion"
    PLAYLIST = "playlist"
    PLAYLIST_INPUTS = "playlist_inputs"
    PLAYLIST_SCRATCH = "playlist_scratch"
    PLAYLIST_DOWNLOAD = "playlist_download"
    PLAYLIST_SEGMENT = "playlist_segment"
    PLAYLIST_SEGMENT_CHECK = "playlist_segment_check"
    PLAYLIST_UPLOAD = "playlist_upload"
    PLAYLIST_MANIFEST = "playlist_manifest"
    PLAYLIST_PUBLISH = "playlist_publish"
    STORAGE = "storage"
    REAPER = "reaper"
    BACKUP = "backup"
    LOG_IMPORT = "log_import"
    INTERFACE = "interface"


class ReportScreen(StrEnum):
    LIBRARY = "library"
    JOURNAL = "journal"
    ERROR_PAGE = "error_page"


_LABELS = {
    "en": {
        "reason": "Reason",
        "stage": "Stage",
        "time": "Time (UTC)",
        "converter": "Converter",
        "attempt": "Attempt",
        "command": "FFmpeg",
        "omitted": "Some output omitted",
        "copied": "Copied from",
        "library": "Library",
        "journal": "Error journal",
        "error_page": "Error page",
    },
    "ru": {
        "reason": "Причина",
        "stage": "Этап",
        "time": "Время (UTC)",
        "converter": "Конвертер",
        "attempt": "Попытка",
        "command": "FFmpeg",
        "omitted": "Часть вывода пропущена",
        "copied": "Скопировано с экрана",
        "library": "Библиотека",
        "journal": "Журнал ошибок",
        "error_page": "Страница ошибки",
    },
}
_STAGE_NAMES_RU = {
    ErrorStage.ADD: "Добавление",
    ErrorStage.WORKER: "Конвертер",
    ErrorStage.CONVERSION: "Конвертация",
    ErrorStage.REMUX: "Подготовка видео",
    ErrorStage.POSTER: "Подготовка постера",
    ErrorStage.LEASE_EXHAUSTION: "Исчерпаны попытки",
    ErrorStage.PLAYLIST: "Сборка плейлиста",
    ErrorStage.PLAYLIST_INPUTS: "Подготовка списка файлов",
    ErrorStage.PLAYLIST_SCRATCH: "Проверка рабочего диска",
    ErrorStage.PLAYLIST_DOWNLOAD: "Загрузка файла из хранилища",
    ErrorStage.PLAYLIST_SEGMENT: "Сборка сегмента плейлиста",
    ErrorStage.PLAYLIST_SEGMENT_CHECK: "Проверка сегмента плейлиста",
    ErrorStage.PLAYLIST_UPLOAD: "Запись сегмента в хранилище",
    ErrorStage.PLAYLIST_MANIFEST: "Проверка манифеста",
    ErrorStage.PLAYLIST_PUBLISH: "Публикация плейлиста",
    ErrorStage.STORAGE: "Хранилище",
    ErrorStage.REAPER: "Очистка",
    ErrorStage.BACKUP: "Резервное копирование",
    ErrorStage.LOG_IMPORT: "Импорт журналов",
    ErrorStage.INTERFACE: "Интерфейс",
}
_DIAGNOSTIC_REASONS = {
    "diagnostic.storage": (
        "Storage operation failed.",
        "Операция с хранилищем завершилась ошибкой.",
    ),
    "diagnostic.reaper": ("Cleanup failed.", "Не удалось выполнить очистку."),
    "diagnostic.backup": ("Backup failed.", "Не удалось создать резервную копию."),
    "diagnostic.log_import": ("Log import failed.", "Не удалось импортировать журнал."),
    "diagnostic.interface": (
        "Could not load the page.",
        "Не удалось открыть страницу.",
    ),
}


def _reason_text(key: str, locale: str) -> str:
    diagnostic = _DIAGNOSTIC_REASONS.get(key)
    if diagnostic is not None:
        return diagnostic[locale == "ru"]
    from orchestrator.web.templates import translator

    return translator(locale)(key)


def _reason_key(key: str) -> str:
    if key in _DIAGNOSTIC_REASONS or key in {
        "reason.unreadable",
        "reason.storage_full",
    }:
        return key
    if (
        key.startswith(("failed.reason.", "playlist.refused."))
        and _reason_text(key, "en") != key
    ):
        return key
    return _FALLBACK_REASON


def _clean_controls(value: str) -> str:
    return "".join(
        character
        for character in value
        if character in "\n\t"
        or unicodedata.category(character) not in {"Cc", "Cf", "Cs"}
    )


def _safe_basename(value: str | None) -> str | None:
    if not value:
        return None
    basename = re.split(r"[/\\]", _clean_controls(value))[-1]
    if not _MEDIA_FILE.fullmatch(basename) or _SENSITIVE.search(basename):
        return None
    stem, _, _extension = basename.rpartition(".")
    if (
        _NETWORK.search(stem)
        or _OPAQUE.search(stem)
        or any(c in basename for c in "?:&=%")
    ):
        return None
    return basename


def _known_basename(value: str, names: frozenset[str]) -> str | None:
    if _SENSITIVE.search(value) or _URL.search(value) or _SIGNED_FRAGMENT.search(value):
        return None
    basename = re.split(r"[/\\]", value)[-1]
    return basename if basename in names else None


def _sanitize_line(line: str, names: frozenset[str]) -> str:
    # Capture textual file references as a unit so paths with spaces do
    # not leave fragments. Preserve a basename only when the caller
    # supplied it from known job metadata.
    def quoted(match: re.Match[str]) -> str:
        value = match["value"]
        basename = _known_basename(value, names)
        if basename is not None:
            return f"{match['quote']}{basename}{match['quote']}"
        if _PATH.search(value) or _NETWORK.search(value) or _URL.search(value):
            return _REDACTED
        return match[0]

    line = _QUOTED.sub(quoted, line)
    # Mask confirmed filenames from the host matcher with a private
    # placeholder generated after stripping control/format characters.
    for number, name in enumerate(sorted(names, key=lambda item: (-len(item), item))):
        line = line.replace(name, f"\x00{number}\x00")
    line = _URL.sub(_REDACTED, line)
    line = _USERINFO.sub(_REDACTED, line)
    line = _PATH.sub(_REDACTED, line)
    line = _NETWORK.sub(_REDACTED, line)
    line = _SIGNED_FRAGMENT.sub(_REDACTED, line)
    line = _OPAQUE.sub(_REDACTED, line)
    line = _MARKUP.sub(_REDACTED, line)
    for number, name in enumerate(sorted(names, key=lambda item: (-len(item), item))):
        line = line.replace(f"\x00{number}\x00", name)
    return line


def _sanitize_stderr(value: str, names: frozenset[str]) -> str:
    lines = _clean_controls(value).split("\n")
    output = []
    in_secret = False
    drop_continuation = False
    drop_next_value = False
    for line in lines:
        # Encoded path segments and URLs have the same disclosure impact
        # as their literal forms. Keep each encoded input line a single
        # unit so an escaped newline cannot hide a credential continuation.
        for _ in range(2):
            if not _ENCODED_BYTE.search(line):
                break
            line = _clean_controls(unquote(line)).replace("\n", " ")
        if _ENCODED_BYTE.search(line):
            line = _REDACTED
        if _BEGIN_SECRET.search(line):
            in_secret = not bool(_END_SECRET.search(line))
            output.append(_REDACTED)
        elif _END_SECRET.search(line):
            if not in_secret:
                # The opening marker may have been in an omitted middle.
                output = [_REDACTED]
            in_secret = False
        elif not in_secret:
            if _SENSITIVE.search(line):
                output.append(_REDACTED)
                drop_continuation = True
                drop_next_value = line.rstrip().endswith((":", "="))
            elif drop_next_value:
                drop_next_value = not line.strip()
            elif drop_continuation and (
                line.startswith((" ", "\t")) or not line.strip()
            ):
                continue
            else:
                output.append(_sanitize_line(line, names))
                drop_continuation = False
    return "\n".join(output).strip("\n")


def _sanitize_argv(argv: tuple[str, ...], names: frozenset[str]) -> tuple[str, ...]:
    if not argv:
        return ()
    executable = re.split(r"[/\\]", argv[0])[-1].lower()
    result = ["ffmpeg" if executable in {"ffmpeg", "ffmpeg.exe"} else _REDACTED]
    expects = None
    for arg in argv[1:]:
        if expects is not None:
            if expects == "file":
                result.append(_known_basename(arg, names) or _REDACTED)
            elif (
                expects == "value"
                and _OPTION_VALUE.fullmatch(arg)
                and not any(
                    regex.search(arg) for regex in (_SENSITIVE, _NETWORK, _OPAQUE)
                )
            ):
                result.append(arg)
            else:
                result.append(_REDACTED)
            expects = None
        elif arg == "-i":
            result.append(arg)
            expects = "file"
        elif arg in _FLAGS:
            result.append(arg)
        elif (option := _OPTION.fullmatch(arg)) and option[1] in _VALUE_OPTIONS:
            result.append(arg)
            expects = "value"
        elif arg.startswith("-"):
            result.append(_REDACTED)
            expects = "unknown"
        else:
            result.append(_known_basename(arg, names) or _REDACTED)
    return tuple(result)


def _crop(value: str, budget: int, *, tail: bool = False) -> tuple[str, bool]:
    data = value.encode("utf-8")
    if len(data) <= budget:
        return value, False
    part = data[-budget:] if tail else data[:budget]
    return part.decode("utf-8", errors="ignore"), True


@dataclass(frozen=True)
class SafeErrorReport:
    reason_key: str
    stage: ErrorStage
    occurred_at: datetime
    attempt: int | None
    converter_alias: str | None
    command: str
    stderr_head: str
    stderr_tail: str
    omitted: bool

    def to_payload(self) -> dict:
        return {
            "version": _VERSION,
            "reason_key": self.reason_key,
            "stage": self.stage.value,
            "occurred_at": self.occurred_at.isoformat(),
            "attempt": self.attempt,
            "converter_alias": self.converter_alias,
            "command": self.command,
            "stderr_head": self.stderr_head,
            "stderr_tail": self.stderr_tail,
            "omitted": self.omitted,
        }

    @classmethod
    def from_payload(cls, payload: dict) -> "SafeErrorReport":
        """Decode the versioned report loaded from the journal."""
        if payload["version"] != _VERSION:
            raise ValueError("Unsupported error report version")
        return cls(
            reason_key=payload["reason_key"],
            stage=ErrorStage(payload["stage"]),
            occurred_at=datetime.fromisoformat(payload["occurred_at"]),
            attempt=payload["attempt"],
            converter_alias=payload["converter_alias"],
            command=payload["command"],
            stderr_head=payload["stderr_head"],
            stderr_tail=payload["stderr_tail"],
            omitted=payload["omitted"],
        )

    def reason_text(self, locale: str) -> str:
        return _reason_text(self.reason_key, locale)

    def stage_text(self, locale: str) -> str:
        return (
            _STAGE_NAMES_RU[self.stage]
            if locale == "ru"
            else self.stage.value.replace("_", " ").capitalize()
        )

    def render(self, locale: str = "en", *, screen: ReportScreen | None = None) -> str:
        labels = _LABELS.get(locale, _LABELS["en"])
        lines = [
            f"{labels['reason']} · {self.reason_text(locale)}",
            f"{labels['stage']} · {self.stage_text(locale)}",
            f"{labels['time']} · {self.occurred_at.isoformat(timespec='seconds')}",
        ]
        if self.converter_alias is not None:
            lines.append(f"{labels['converter']} · {self.converter_alias}")
        if self.attempt is not None:
            lines.append(f"{labels['attempt']} · {self.attempt}")
        if self.command:
            lines.append(f"{labels['command']} · {self.command}")
        if self.stderr_head:
            lines.append(self.stderr_head)
        if self.omitted:
            lines.append(f"[{labels['omitted']}]")
        if self.stderr_tail:
            lines.append(self.stderr_tail)
        if screen is not None:
            lines.append(f"{labels['copied']} · {labels[ReportScreen(screen).value]}")
        return "\n".join(lines)


def build_report(
    *,
    reason_key: str,
    stage: ErrorStage,
    occurred_at: datetime,
    attempt: int | None = None,
    converter_alias: str | None = None,
    ffmpeg: "FfmpegFailureContext | None" = None,
    source_basename: str | None = None,
    destination_basename: str | None = None,
) -> SafeErrorReport:
    """Build a bounded report from typed metadata and optional raw FFmpeg data.

    The alias, names and timestamp are server-owned job metadata. Worker
    details must enter through `ffmpeg` and may not override those values.
    """
    if occurred_at.tzinfo is None or occurred_at.utcoffset() is None:
        raise ValueError("Error report time must be timezone aware")
    alias = (
        converter_alias
        if converter_alias and _ALIAS.fullmatch(converter_alias)
        else None
    )
    command = head = tail = ""
    omitted = False
    if ffmpeg is not None:
        destination = _safe_basename(destination_basename)
        if destination_basename and _EDITION_OUTPUT.fullmatch(destination_basename):
            # The caller supplies the known edition scratch filename.
            destination = destination_basename
        names = frozenset(filter(None, (_safe_basename(source_basename), destination)))
        command, command_cut = _crop(
            shlex.join(_sanitize_argv(ffmpeg.argv, names)), _ARGUMENT_BYTES
        )
        if ffmpeg.stderr_omitted:
            # An arbitrary byte edge can land inside a path or credential.
            raw_head = ffmpeg.stderr_head.rpartition("\n")[0]
            raw_tail = ffmpeg.stderr_tail.partition("\n")[2]
            head, head_cut = _crop(
                _sanitize_stderr(raw_head, names), _STDERR_EDGE_BYTES
            )
            tail, tail_cut = _crop(
                _sanitize_stderr(raw_tail, names), _STDERR_EDGE_BYTES, tail=True
            )
        else:
            output = _sanitize_stderr(ffmpeg.stderr_head + ffmpeg.stderr_tail, names)
            if len(output.encode("utf-8")) <= 2 * _STDERR_EDGE_BYTES:
                head, head_cut, tail_cut = output, False, False
            else:
                head, head_cut = _crop(output, _STDERR_EDGE_BYTES)
                tail, tail_cut = _crop(output, _STDERR_EDGE_BYTES, tail=True)
        omitted = (
            ffmpeg.argv_omitted
            or ffmpeg.stderr_omitted
            or command_cut
            or head_cut
            or tail_cut
        )
    return SafeErrorReport(
        reason_key=_reason_key(reason_key),
        stage=ErrorStage(stage),
        occurred_at=occurred_at.astimezone(timezone.utc),
        attempt=attempt
        if type(attempt) is int and 0 <= attempt <= 2_147_483_647
        else None,
        converter_alias=alias,
        command=command,
        stderr_head=head,
        stderr_tail=tail,
        omitted=omitted,
    )
