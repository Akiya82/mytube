"""Tripwires over the edge template and its official nginx startup path.

`test_the_delivery_server_block_is_byte_identical_to_the_pinned_digest` and
`test_every_delivery_location_the_edge_proxies_is_exempt_from_the_hostname_check`
guard the delivery block of the edge template and the hostname exemption
of every delivery location. The digest has been re-pinned three times, each
time deliberately: once for the playlist `location /p/` block and its
`error_page 425` mapping, once for the fifth `error_page 423`
mapping, `EDITION_PREPARING_STATUS`'s own line, and once for the per-viewer
`blob_clients` log on the object-storage location -- see `DELIVERY_DIGEST`'s own
comment for what each re-pin was taken after. Below both of the original
tests is a third and fourth: this project adopted a pinned digest
precisely because a comment asking a future reader to remember one line is
not enforcement, and relying on exactly that to keep an application status
constant and a template directive in agreement would be the same mistake
one file over -- so `test_the_not_ready_status_the_application_answers_is_mapped_to_a_clip`
ties `orchestrator.web.routes_playlists.PLAYLIST_NOT_READY_STATUS` to the
template's own `error_page` mapping, parsed out of the template rather than
restated as a literal, and
`test_the_preparing_status_the_application_answers_is_mapped_to_a_clip`
does the identical thing for `orchestrator.resolve.EDITION_PREPARING_STATUS`.
"""

import hashlib
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATE_PATH = REPO_ROOT / "edge" / "nginx.conf.template"

# The line the admin `server` block is appended directly after. Not one
# byte before this line may change -- the admin block is appended, not
# interleaved.
SENTINEL = "# ==== admin surface begins here ===="

# Taken from the template by computing sha256 over everything before
# SENTINEL (UTF-8 bytes) -- pasted here as a literal, never recomputed
# from the same file at test time, which would make this test always
# pass. Re-pinned three times, each time deliberately: once after the playlist
# playlist edit to the delivery block (a fourth `location /p/` block
# mirroring `/v/`, and a fourth `error_page 425 ... playlist-not-ready.mp4`
# mapping), and once more for a one-line addition, a
# fifth `error_page 423 ... preparing.mp4` mapping -- the only re-pin
# that one needed, since the public prefix location needed no change
# and every numbered/edition address reaches the application through the
# existing `location /v/` block unmodified. The third added a second
# `access_log` to the object-storage location (`log_format blob_clients` and
# the volatile map that keeps slice subrequests out of it), so what a remote
# player actually fetched can be read after a session. The fourth pins the
# delivery-scoped real-IP hook and UTC daily log paths with canonical addresses.
DELIVERY_DIGEST = "38b9acfefb1c3eb413573c6a7176d373dd2294d6880c1ddaf37bee4a82457cad"

# A prefix `location` block (not a regex `location ~ ...` block) whose body
# proxies to the `orchestrator` upstream. The object-storage location is a
# regex location and is deliberately excluded by this same shape -- it
# never reaches the application at all.
_LOCATION_BLOCK = re.compile(r"location\s+(/\S+)\s*\{")


def _delivery_location_prefixes(head_text: str) -> list[str]:
    """Every prefix `location` in `head_text` whose body proxies to the
    `orchestrator` upstream -- the addresses a foreign hostname arrives on
    legitimately, because the edge overwrites the forwarded host on every
    request it proxies to them.
    """
    prefixes = []
    for match in _LOCATION_BLOCK.finditer(head_text):
        start = match.end() - 1  # the opening brace itself
        depth = 0
        i = start
        while i < len(head_text):
            if head_text[i] == "{":
                depth += 1
            elif head_text[i] == "}":
                depth -= 1
                if depth == 0:
                    break
            i += 1
        body = head_text[start : i + 1]
        if "proxy_pass http://orchestrator" in body:
            prefixes.append(match.group(1))
    return prefixes


def test_the_delivery_server_block_is_byte_identical_to_the_pinned_digest():
    text = TEMPLATE_PATH.read_text(encoding="utf-8")
    head, sep, _tail = text.partition(SENTINEL)

    assert sep, (
        f"the sentinel {SENTINEL!r} is missing from {TEMPLATE_PATH} -- the "
        "admin server block has not been appended after it yet, "
        "or somebody removed the marker this test is pinned to"
    )
    digest = hashlib.sha256(head.encode("utf-8")).hexdigest()
    assert digest == DELIVERY_DIGEST, (
        "the delivery server block (everything before the sentinel) changed "
        f"at least one byte -- computed {digest}, pinned {DELIVERY_DIGEST}"
    )


def test_the_edge_template_never_gains_a_subrequest_authorisation_directive():
    text = TEMPLATE_PATH.read_text(encoding="utf-8")
    assert "auth_request" not in text, (
        "auth_request appeared in the edge template -- the subrequest "
        "authorisation mechanism was deliberately not chosen for the "
        "delivery path; a login on this template's delivery "
        "server block breaks every viewer"
    )


def test_the_admin_block_does_not_proxy_the_health_endpoint():
    text = TEMPLATE_PATH.read_text(encoding="utf-8")
    _head, _sep, tail = text.partition(SENTINEL)

    assert re.search(r"location\s*=\s*/healthz\s*\{[^}]*return\s+404", tail), (
        "the admin server block must refuse /healthz with a bare 404 -- an "
        "anonymous endpoint that runs a database query has no reason to be "
        "reachable from the public internet"
    )


def test_every_delivery_location_the_edge_proxies_is_exempt_from_the_hostname_check():
    from orchestrator.auth import HOST_EXEMPT_PREFIXES

    text = TEMPLATE_PATH.read_text(encoding="utf-8")
    head, _sep, _tail = text.partition(SENTINEL)

    prefixes = _delivery_location_prefixes(head)

    # Pinned so a future change to the regex above cannot silently turn
    # this test into a no-op that finds nothing and asserts nothing. Three
    # since the playlist `location /p/` joined `/v/` and
    # `/refresh/` -- this is that deliberate update, not a future one.
    assert len(prefixes) == 3, (
        f"expected exactly three delivery locations proxying to orchestrator "
        f"in the template as it stands, found {prefixes!r} -- if this "
        "assertion is what changed, update the count deliberately rather "
        "than deleting it"
    )

    for prefix in prefixes:
        assert prefix in HOST_EXEMPT_PREFIXES, (
            f"the edge proxies {prefix!r} to the orchestrator, forwarding "
            "its own hostname on every request -- but orchestrator.auth."
            "HOST_EXEMPT_PREFIXES does not exempt it from the interface "
            "hostname check, so every viewer request through this address "
            "would be refused with a plain-text 400 it cannot render. Add "
            f"{prefix!r} to HOST_EXEMPT_PREFIXES in orchestrator/auth.py"
        )


def test_the_not_ready_status_the_application_answers_is_mapped_to_a_clip():
    """Changing `PLAYLIST_NOT_READY_STATUS` in the application without
    updating this template's own `error_page` mapping would leave a
    player receiving a status the delivery block does not map to any
    clip -- it renders as the black screen the fourth clip exists to
    abolish, with the whole suite otherwise green. Asserts the number is
    parsed out of the template, never restated as a literal here.
    """
    from orchestrator.web.routes_playlists import PLAYLIST_NOT_READY_STATUS

    text = TEMPLATE_PATH.read_text(encoding="utf-8")

    match = re.search(
        r"error_page\s+(\d+)\s+=200\s+/errors/playlist-not-ready\.mp4;", text
    )
    assert match, (
        "no `error_page <code> =200 /errors/playlist-not-ready.mp4;` "
        "directive found in the template"
    )
    assert int(match.group(1)) == PLAYLIST_NOT_READY_STATUS, (
        f"the template maps status {match.group(1)} to the not-ready clip, "
        f"but the application's PLAYLIST_NOT_READY_STATUS is "
        f"{PLAYLIST_NOT_READY_STATUS} -- a player receiving the real status "
        "would get no mapped clip at all and see a black screen"
    )


def test_the_preparing_status_the_application_answers_is_mapped_to_a_clip():
    """The identical tripwire, one status code lower in the same table:
    changing `EDITION_PREPARING_STATUS` without updating the template's own
    `error_page` mapping would leave a still-converting episode's address
    answering a status the delivery block does not map to any clip.
    """
    from orchestrator.resolve import EDITION_PREPARING_STATUS

    text = TEMPLATE_PATH.read_text(encoding="utf-8")

    match = re.search(r"error_page\s+(\d+)\s+=200\s+/errors/preparing\.mp4;", text)
    assert match, (
        "no `error_page <code> =200 /errors/preparing.mp4;` directive "
        "found in the template"
    )
    assert int(match.group(1)) == EDITION_PREPARING_STATUS, (
        f"the template maps status {match.group(1)} to the preparing clip, "
        f"but the application's EDITION_PREPARING_STATUS is "
        f"{EDITION_PREPARING_STATUS} -- a viewer of a still-converting "
        "episode would get no mapped clip at all and see a black screen"
    )


_TEST_EDITION = "11111111-1111-1111-1111-111111111111"
_TEST_SECRET = "edge-fixture-secret"
_EDGE_IMAGE = "nginx:1.27-alpine"


def _docker(*args, check=True):
    return subprocess.run(
        ["docker", *args], check=check, capture_output=True, text=True, timeout=40
    )


@pytest.fixture
def edge_command(tmp_path):
    edge = TEMPLATE_PATH.parent
    # The unprivileged nginx worker must be able to traverse these
    # bind-mounted directories on Linux, where pytest's root is 0700.
    tmp_path.chmod(0o755)
    (tmp_path / "bucket").mkdir(mode=0o755)
    (tmp_path / "bucket" / f"{_TEST_EDITION}.mp4").write_bytes(b"fixture-body")
    (tmp_path / "not-found.mp4").write_text("fixture-stub")
    upstream = tmp_path / "upstream.conf"
    upstream.write_text("server { listen 8333; root /fixture; }\n")
    mounts = (
        (
            edge / "15-delivery-realip.envsh",
            "/docker-entrypoint.d/15-delivery-realip.envsh",
        ),
        (TEMPLATE_PATH, "/etc/nginx/templates/default.conf.template"),
        (
            edge / "cache-memory.conf.template",
            "/etc/nginx/templates/snippets/cache.conf.template",
        ),
        (tmp_path, "/fixture"),
        (tmp_path, "/etc/nginx/errors"),
        (upstream, "/etc/nginx/conf.d/test-upstream.conf"),
    )
    env = {
        "NGINX_ENVSUBST_FILTER": "^MYTUBE_",
        "MYTUBE_ADMIN_FQDN": "admin.example",
        "MYTUBE_TRUSTED_PROXY": "192.0.2.90/32",
        "MYTUBE_CACHE_SIZE": "8m",
        "MYTUBE_CACHE_INACTIVE": "1h",
        "MYTUBE_CACHE_LOCK_TIMEOUT": "5s",
        "MYTUBE_S3_SCHEME": "http",
        "MYTUBE_S3_UPSTREAM": "127.0.0.1:8333",
        "MYTUBE_S3_HOST": "storage",
        "MYTUBE_S3_BUCKET": "bucket",
        "MYTUBE_SLICE_SIZE": "4",
        "MYTUBE_SECURE_LINK_SECRET": _TEST_SECRET,
        "TZ": "UTC",
    }

    def command(extra_env, *, daemon=False):
        args = ["run", "--rm", "--network", "none", "--add-host", "api:127.0.0.1"]
        if daemon:
            args.append("-d")
        for source, target in mounts:
            args.extend(["-v", f"{source}:{target}:ro"])
        for key, value in (env | extra_env).items():
            args.extend(["-e", f"{key}={value}"])
        return [*args, _EDGE_IMAGE]

    return command


@pytest.mark.integration
@pytest.mark.parametrize(
    ("peers", "forwarded_headers", "expected"),
    [
        ("", ("198.51.100.31",), ("127.0.0.1",)),
        (
            "127.0.0.1/32,2001:db8::11/128",
            ("198.51.100.90, 198.51.100.31", "2001:db8::22", None),
            ("198.51.100.31", "2001:db8::22", "127.0.0.1"),
        ),
        ("192.0.2.0/28,2001:db8::/124", ("198.51.100.31",), ("127.0.0.1",)),
    ],
)
def test_official_entrypoint_renders_and_writes_scoped_daily_delivery_logs(
    edge_command, peers, forwarded_headers, expected
):
    from orchestrator.signing import sign_blob_url

    config = {"MYTUBE_DELIVERY_REALIP_PEERS": peers}
    result = _docker(*edge_command(config), "nginx", "-T", check=False)
    assert result.returncode == 0, result.stderr
    rendered = result.stdout
    delivery, _, admin = rendered.partition(SENTINEL)
    if peers:
        assert "real_ip_header X-Forwarded-For;" in delivery
        assert "real_ip_recursive off;" in delivery
        for peer in peers.split(","):
            assert f"set_real_ip_from {peer};" in delivery
    else:
        assert "set_real_ip_from" not in delivery
        assert "real_ip_header" not in delivery
    assert "set_real_ip_from 192.0.2.90/32;" in admin
    assert all(f"set_real_ip_from {peer};" not in admin for peer in peers.split(","))

    container = _docker(*edge_command(config, daemon=True)).stdout.strip()
    try:
        request = ["exec", container, "wget", "-q", "-O", "-"]
        for _ in range(25):
            probe = _docker(
                *request, "http://127.0.0.1/edge-fixture-missing", check=False
            )
            if probe.returncode == 0:
                break
            time.sleep(0.1)
        assert probe.returncode == 0, _docker("logs", container, check=False).stderr
        assert probe.stdout == "fixture-stub"
        assert (
            _docker(
                *request,
                "--header",
                "Host: admin.example",
                "http://127.0.0.1/healthz",
                check=False,
            ).returncode
            != 0
        )

        sig, expires = sign_blob_url(_TEST_EDITION, _TEST_SECRET, 3600)
        path = f"/blob/{_TEST_EDITION}.mp4?sig={sig}&exp={expires}"
        for forwarded in forwarded_headers:
            result = _docker(
                "exec",
                container,
                "sh",
                "-c",
                """{
                    printf 'GET %s HTTP/1.1\r\nHost: 127.0.0.1\r\nRange: bytes=0-8\r\n' "$1"
                    if [ -n "$2" ]; then printf 'X-Forwarded-For: %s\r\n' "$2"; fi
                    printf 'Connection: close\r\n\r\n'
                    sleep 1
                } | nc -w 5 127.0.0.1 80""",
                "_",
                path,
                forwarded or "",
            )
            header, _, body = result.stdout.partition("\n\n")
            assert header.startswith("HTTP/1.1 206"), (
                result.stdout,
                _docker("logs", container, check=False).stderr,
            )
            assert body == "fixture-b"

        for stem, address_column in (("blob_access", 7), ("blob_clients", 1)):
            output = _docker(
                "exec",
                container,
                "sh",
                "-c",
                f"for log in /var/log/nginx/delivery/{stem}.*.log; do "
                'printf "file:%s\\n" "${log##*/}"; cat "$log"; done',
            ).stdout
            assert sig not in output
            assert "198.51.100.90" not in output
            addresses = []
            for line in output.splitlines():
                if line.startswith("file:"):
                    day = line.split(".")[1]
                else:
                    fields = line.split()
                    stamp = datetime.fromisoformat(fields[0])
                    assert stamp.utcoffset().total_seconds() == 0
                    assert stamp.date().isoformat() == day
                    addresses.append(fields[address_column])
            if stem == "blob_clients":
                assert addresses == list(expected)
            else:
                # The slice log includes the extra ranges but keeps the same
                # canonical address for each of the request's subrequests.
                assert len(addresses) > len(expected)
                assert set(addresses) == set(expected)
    finally:
        _docker("rm", "-f", container, check=False)


@pytest.mark.integration
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("PEERS", "10.0.0.0/8"),
        ("PEERS", "2001:db8::/64"),
        ("PEERS", "198.51.100.9/28"),
        ("PEERS", "2001:db8::1/124"),
        ("PEERS", "2001:::1/128"),
        ("PEERS", "127.0.0.1/32\nset_real_ip_from 0.0.0.0/0;"),
        ("HEADER", "X-Forwarded-For;"),
        ("RECURSIVE", "unexpected"),
    ],
)
def test_official_entrypoint_refuses_invalid_delivery_realip(
    edge_command, field, value
):
    env = {"MYTUBE_DELIVERY_REALIP_PEERS": "127.0.0.1/32"}
    env[f"MYTUBE_DELIVERY_REALIP_{field}"] = value
    result = _docker(*edge_command(env), "nginx", "-t", check=False)
    assert result.returncode != 0
    assert "invalid delivery real-IP configuration" in result.stderr
    assert value not in result.stderr
