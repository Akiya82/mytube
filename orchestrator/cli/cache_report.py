"""cache-report: turn the cache criterion into a command with an exit
code, instead of a phrase someone eyeballs at 3am after movie night.

The regex below is synchronized field-for-field, in the same order, with
the `log_format cache_audit` directive in edge/nginx.conf.template:

    log_format cache_audit '$time_iso8601 $uri $slice_range '
                            '$upstream_cache_status $status $body_bytes_sent '
                            '$client_range_start $remote_addr';

If that directive's field list or order ever changes, this regex must
change with it -- a silent mismatch does not error, it just parses zero
lines, which is exactly the failure mode the zero-parsed-lines guard below
exists to catch instead of quietly reporting "no violations found". The
last two fields are optional to support six- and seven-field historical
logs. The eighth field is a validated IPv4 or IPv6 address. The report
omits viewer addresses and remains safe to paste into a public issue.

**What "empty slice_range" actually means, and what changed here.** Live
measurement against this exact stack (two full downloads of the same
title, cold then warm) established that nginx's slice module serves the
first slice a client asks for directly inside the master request, not as
an internal-redirect subrequest -- so a master-request line never gets its
own `bytes=N-...` line, and a download of N chunks therefore produces
exactly N log lines, not N+1 (matching the 64-vs-65 discrepancy already
recorded in docs/experiments/07-object-storage.md; that observation is
still correct). What was wrong was the inference drawn from it: an earlier
version of this module bucketed every master-request line under the
literal `-`, on the assumption that "the first slice a client asks for" is
always slice #1. It is not -- it is whichever slice the client's own
request started in, and a client that opens with a mid-file Range request
starts there, not at byte 0. Bucketing every such line under one literal
key meant every viewer's opening request collided in the same phantom
bucket regardless of where each one actually seeked to, so the reported
chunk count grew with the number of viewers instead of measuring anything
about storage.

The fix: `$client_range_start` (added to `log_format cache_audit` in the
same change as this module) records the offset the client's request
itself began at. A master-request line is now attributed by flooring that
offset to a `MYTUBE_SLICE_SIZE` boundary and building the same key shape
nginx writes into `$slice_range` for a subrequest -- so a master line and
a subrequest line for the same slice merge into one bucket, and a genuine
double fetch of that slice is still caught, named by its real byte range.
A line whose offset cannot be trusted -- absent (it predates this change)
or not a plain digit string (the nginx map's own "unknown" fallback, e.g.
a multi-range request) -- is counted as unattributed and never guessed
into chunk zero; see `_align_master_line_range` and the unattributed-count
reporting below.
"""

import os
import re
from collections import Counter
from datetime import date, datetime, timezone
from ipaddress import ip_address
from pathlib import Path

from orchestrator.cli.cache_warm import _parse_size

LINE_RE = re.compile(
    r"(?P<time>\S+) (?P<uri>\S+) (?P<slice_range>\S+) "
    r"(?P<cache_status>\S+) (?P<status>\d+) (?P<bytes>\d+)"
    r"(?: (?P<client_range_start>\S+)(?: (?P<remote_addr>\S+))?)?"
)
_DAILY_LOG_NAME = re.compile(r"blob_access\.(\d{4}-\d{2}-\d{2})\.log")

# Statuses that mean nginx went to storage for this chunk. HIT and
# UPDATING mean it did not -- UPDATING is served stale while a background
# refresh happens (proxy_cache_use_stale updating), not a new fetch
# on this request.
UPSTREAM_STATUSES = {"MISS", "EXPIRED", "STALE"}

INSUFFICIENT_DATA_EXIT_CODE = 2
VIOLATION_EXIT_CODE = 1
OK_EXIT_CODE = 0


def parse_log_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def parse_access_line(line: str) -> re.Match | None:
    record = LINE_RE.fullmatch(line.rstrip("\r\n"))
    if record is not None and record["remote_addr"] is not None:
        address = record["remote_addr"]
        if "%" in address:
            return None
        try:
            ip_address(address)
        except ValueError:
            return None
    return record


def daily_log_directory(legacy: Path) -> Path:
    return legacy.parent / "delivery"


def daily_log_path(legacy: Path, day: date) -> Path:
    return daily_log_directory(legacy) / f"blob_access.{day.isoformat()}.log"


def _report_paths(
    legacy: Path, since: datetime | None, include_daily: bool
) -> list[Path]:
    if not include_daily or legacy.name != "blob_access.log":
        return [legacy]
    paths = [legacy] if legacy.exists() else []
    try:
        candidates = sorted(daily_log_directory(legacy).iterdir())
    except FileNotFoundError:
        candidates = []
    for candidate in candidates:
        match = _DAILY_LOG_NAME.fullmatch(candidate.name)
        if match is None:
            continue
        try:
            day = date.fromisoformat(match[1])
        except ValueError:
            continue
        if since is None or day >= since.date():
            paths.append(candidate)
    return paths


def _log_lines(paths: list[Path]):
    seen = set()
    for path in paths:
        with path.open(encoding="utf-8", errors="replace") as log:
            stat = os.fstat(log.fileno())
            identity = (stat.st_dev, stat.st_ino)
            if identity not in seen:
                seen.add(identity)
                yield from log


def _align_master_line_range(offset_str: str | None, slice_size: int) -> str | None:
    """Resolve the slice a master-request line (empty `$slice_range`)
    actually fetched, from the client's own start offset.

    Returns the aligned range in the exact shape nginx writes into
    `$slice_range` for a subrequest ("bytes=<start>-<end>"), or None when
    the offset cannot be trusted: absent (the log line predates
    `$client_range_start`) or not a plain digit string (the nginx map's
    own "-" fallback for a header it could not parse, e.g. a multi-range
    request). Callers must count a None result as unattributed, never as
    chunk zero.
    """
    if offset_str is None or not offset_str.isdigit():
        return None
    offset = int(offset_str)
    aligned = (offset // slice_size) * slice_size
    return f"bytes={aligned}-{aligned + slice_size - 1}"


def cache_report(
    log_path: str, since: str | None = None, *, include_daily: bool = True
) -> int:
    """Report storage re-fetches in the legacy and daily cache audit logs.

    An explicit path can opt out of looking for daily siblings.

    Returns the process exit code: 0 if no chunk was fetched from storage
    more than once, 1 if the cache criterion was violated, and 2 if there was
    not enough data to say either way. Insufficient data covers three
    cases, all reported the same way rather than as a false "0 violations":
    zero parsed lines (empty log, no line matched the format, or `--since`
    filtered everything out); lines parsed but none of them attributable to
    any chunk (a log window recorded entirely before the edge picked up
    `$client_range_start`, or entirely multi-range requests); and a
    misconfigured edge (missing
    `log_subrequest on;`) or a format drift between this regex and
    `cache_audit`.
    """
    read_count = 0
    since_dt = parse_log_time(since) if since else None
    slice_size = _parse_size(os.environ.get("MYTUBE_SLICE_SIZE", "1m"))

    per_slice: Counter[tuple[str, str]] = Counter()
    upstream_hits: Counter[tuple[str, str]] = Counter()
    parsed_count = 0
    unattributed_count = 0

    try:
        paths = _report_paths(Path(log_path), since_dt, include_daily)
        for line in _log_lines(paths):
            if not line.strip():
                continue
            read_count += 1
            m = parse_access_line(line)
            if not m:
                continue

            if since_dt is not None:
                try:
                    line_time = parse_log_time(m["time"])
                except ValueError:
                    continue
                if line_time < since_dt:
                    continue

            parsed_count += 1

            if m["slice_range"] != "-":
                # Subrequest line: nginx already names the exact slice it
                # fetched, nothing to attribute.
                key = (m["uri"], m["slice_range"])
            else:
                aligned = _align_master_line_range(m["client_range_start"], slice_size)
                if aligned is None:
                    unattributed_count += 1
                    continue
                key = (m["uri"], aligned)

            per_slice[key] += 1
            if m["cache_status"] in UPSTREAM_STATUSES:
                upstream_hits[key] += 1
    except OSError:
        print("not enough data: a selected edge log could not be read")
        return INSUFFICIENT_DATA_EXIT_CODE

    if parsed_count == 0:
        print(
            "not enough data: read "
            f"{read_count} line(s), 0 of them parsed -- "
            "there is nothing to measure, which does not mean there are no violations"
        )
        print(
            "likely cause: edge/nginx.conf.template's "
            "location ~ ^/blob/ does not have `log_subrequest on;` enabled, "
            "or access_log's format has drifted from log_format cache_audit"
        )
        return INSUFFICIENT_DATA_EXIT_CODE

    if not per_slice:
        print(
            "not enough data: read "
            f"{read_count} line(s), parsed {parsed_count}, but none of them "
            "attributable to any chunk -- there is nothing to measure, "
            "which does not mean there are no violations"
        )
        print(
            "likely cause: the whole log window was recorded before the "
            "client offset field existed (edge has not been recreated "
            "yet), or it is entirely multi-range requests"
        )
        return INSUFFICIENT_DATA_EXIT_CODE

    total_slices = len(per_slice)
    total_requests = sum(per_slice.values())
    total_upstream = sum(upstream_hits.values())
    hit_ratio = 1 - (total_upstream / total_requests) if total_requests else 0.0
    worst = sorted(
        (k for k, v in upstream_hits.items() if v > 1),
        key=lambda k: upstream_hits[k],
        reverse=True,
    )

    print(f"lines read: {read_count}, parsed: {parsed_count}")
    print(f"unique chunks: {total_slices}, HIT ratio: {hit_ratio:.1%}")
    print(f"chunks with more than one request to storage: {len(worst)}")
    for uri, rng in worst[:10]:
        print(f"  {uri} {rng}: {upstream_hits[(uri, rng)]} requests to storage")
    if unattributed_count:
        print(
            f"not attributable to any chunk: {unattributed_count} line(s) -- "
            "likely cause: the lines were recorded before the client "
            "offset field existed, or they are multi-range requests"
        )

    return VIOLATION_EXIT_CODE if worst else OK_EXIT_CODE
