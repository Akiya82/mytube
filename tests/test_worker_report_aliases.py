import json
import uuid

import httpx
import pytest
from conftest import WORKER_TOKEN
from pydantic import ValidationError

from mytube_media.runner import FfmpegStage, FfmpegStderrCapture
from orchestrator.config import Settings, get_settings
from orchestrator.db import error_journal, queries
from orchestrator.main import app
from worker.client import WorkerClient


@pytest.fixture(autouse=True)
def clear_settings_cache(settings):
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.parametrize("alias", ["-gpu", "gpu-", "g.p.u", " gpu", "а", "a" * 33])
def test_report_alias_must_be_a_short_public_label(monkeypatch, alias):
    monkeypatch.setenv("MYTUBE_CONVERTER_REPORT_ALIASES", json.dumps({"worker": alias}))
    with pytest.raises(ValidationError, match="converter_report_aliases"):
        Settings()


def test_no_aliases_are_assumed_by_default():
    assert get_settings().converter_report_aliases == {}


async def _running_conversion(conn, worker):
    edition_id = uuid.uuid4()
    title_id = await queries.create_title_with_edition(
        conn,
        "Failure fixture",
        f"failure-{edition_id.hex}",
        edition_id,
        f"{edition_id}.mp4",
        status="preparing",
    )
    await conn.execute(
        "UPDATE editions SET status = 'preparing' WHERE id = $1", edition_id
    )
    job = await queries.enqueue_job(
        conn,
        kind="transcode",
        title_id=title_id,
        edition_id=edition_id,
        source_path="movies/Space Film.mkv",
    )
    await conn.execute(
        "UPDATE jobs SET status = 'running', worker_name = $2, attempts = 2, "
        "started_at = now(), heartbeat_at = now() WHERE id = $1",
        job,
        worker,
    )
    return job, edition_id


@pytest.mark.integration
@pytest.mark.parametrize(
    "lease_owner, label",
    [
        ("worker-one", "gpu-1"),
        ("node-two.private.test", "gpu-2"),
        ("socket.private.test", None),
    ],
)
async def test_worker_report_uses_the_accepted_lease_alias_and_sanitizes_its_capture(
    raw_conn, app_pool, monkeypatch, caplog, lease_owner, label
):
    monkeypatch.setenv(
        "MYTUBE_CONVERTER_REPORT_ALIASES",
        '{"worker-one":"gpu-1","node-two.private.test":"gpu-2"}',
    )
    job, edition = await _running_conversion(raw_conn, lease_owner)
    auth = {"Authorization": f"Bearer {WORKER_TOKEN}"}
    old_body = {
        "protocol": 4,
        "worker": lease_owner,
        "attempt": 2,
        "reason_key": "failed.reason.gpu_out_of_memory",
        "detail": "legacy-secret-canary".ljust(4096, "x"),
    }
    argv = [
        "ffmpeg",
        "-i",
        "/private/movies/Space Film.mkv",
        "-c:v",
        "h264_nvenc",
        "-preset",
        lease_owner,
        "/scratch/output.mp4",
    ]
    stderr = FfmpegStderrCapture()
    stderr.feed(
        b"Input #0 from '/private/movies/Space Film.mkv'\n"
        + b"\n" * 20_000
        + f"Encoder host {lease_owner}\n".encode()
        + b"Authorization: Bearer wire-secret-canary\nEncoder out of memory\n"
    )
    capture = stderr.context(argv, FfmpegStage.CONVERSION)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        for overrides in ({"attempt": 1}, {"worker": "fake-authority.private.test"}):
            declined = await client.post(
                f"/worker/jobs/{job}/failed",
                headers=auth,
                json={**old_body, **overrides},
            )
            assert declined.status_code == 409
        assert (
            await raw_conn.fetchval(
                "SELECT count(*) FROM error_incidents WHERE edition_id = $1", edition
            )
            == 0
        )

        worker = WorkerClient(
            base_url="http://testserver",
            token=WORKER_TOKEN,
            worker_name=lease_owner,
            transport=httpx.ASGITransport(app=app),
        )
        try:
            await worker.failed(
                job,
                attempt=2,
                reason_key=old_body["reason_key"],
                detail=old_body["detail"],
                failure_context=capture,
            )
        finally:
            await worker.aclose()
        duplicate = await client.post(
            f"/worker/jobs/{job}/failed",
            headers=auth,
            json={**old_body, "converter_alias": "payload-spoof"},
        )
        assert duplicate.status_code == 409

    incidents = await raw_conn.fetch(
        "SELECT * FROM error_incidents WHERE edition_id = $1", edition
    )
    assert len(incidents) == 1
    report = error_journal.read_report(incidents[0])
    assert report.converter_alias == label
    assert report.attempt == 2
    assert report.stage.value == "conversion"
    text = report.render()
    assert "Space Film.mkv" in text
    assert "h264_nvenc" in text
    assert "output.mp4" in report.command
    assert "Encoder out of memory" in text
    assert report.omitted
    for private in (
        lease_owner,
        "/private/",
        "legacy-secret-canary",
        "wire-secret-canary",
        "payload-spoof",
    ):
        assert private not in text
        assert private not in caplog.text


@pytest.mark.integration
async def test_old_worker_and_journal_failure_roll_back_the_attempt_together(
    raw_conn,
    app_pool,
    monkeypatch,
):
    lease_owner = "old-worker"
    job, edition = await _running_conversion(raw_conn, lease_owner)

    async def fail_journal(*args, **kwargs):
        raise RuntimeError("journal is unavailable")

    auth = {"Authorization": f"Bearer {WORKER_TOKEN}"}
    body = {
        "protocol": 4,
        "worker": lease_owner,
        "attempt": 2,
        "reason_key": "failed.reason.upload",
    }
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        with monkeypatch.context() as override:
            override.setattr(error_journal, "record_terminal", fail_journal)
            response = await client.post(
                f"/worker/jobs/{job}/failed", headers=auth, json=body
            )
        assert response.status_code == 503
        assert (
            await raw_conn.fetchval("SELECT status FROM jobs WHERE id = $1", job)
            == "running"
        )
        assert (
            await raw_conn.fetchval(
                "SELECT status FROM editions WHERE id = $1", edition
            )
            == "preparing"
        )
        accepted = await client.post(
            f"/worker/jobs/{job}/failed",
            headers=auth,
            json={**body, "converter_alias": "payload-spoof"},
        )

    assert accepted.status_code == 204
    row = await raw_conn.fetchrow(
        "SELECT report FROM error_incidents WHERE edition_id = $1", edition
    )
    report = error_journal.read_report(row)
    assert report.converter_alias is None
    assert report.command == ""
    assert report.stage.value == "worker"
