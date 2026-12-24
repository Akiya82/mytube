from datetime import datetime, timedelta, timezone
from html import unescape
from uuid import uuid4

import httpx
import pytest
from conftest import ADMIN_FQDN, SESSION_COOKIE

from orchestrator.config import get_settings
from orchestrator.db import error_journal, queries
from orchestrator.error_reports import ErrorStage, ReportScreen, build_report
from orchestrator.main import app

_ORIGIN = "https://testserver"


@pytest.fixture(autouse=True)
def clear_settings(settings):
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _client(authenticated=False):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=_ORIGIN,
        cookies=SESSION_COOKIE if authenticated else None,
    )


@pytest.fixture
async def journal_pool(app_pool):
    rows = set()
    resource = str(uuid4())
    yield app_pool, rows, resource
    async with app_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM error_incidents WHERE id = ANY($1::uuid[])", list(rows)
        )
        await conn.execute(
            "DELETE FROM error_producer_events WHERE resource = $1", resource
        )


@pytest.mark.integration
async def test_journal_lists_unread_first_and_only_marks_named_incident(
    journal_pool, signed_in
):
    pool, ids, resource = journal_pool
    now = datetime.now(timezone.utc)
    scope = {"producer": "reaper", "operation": "delete", "resource": resource}
    old = build_report(
        reason_key="diagnostic.backup",
        stage=ErrorStage.BACKUP,
        occurred_at=now,
    )
    newest = build_report(
        reason_key="diagnostic.reaper",
        stage=ErrorStage.REAPER,
        occurred_at=now + timedelta(seconds=2),
    )
    async with pool.acquire() as conn:
        unread_before = await error_journal.unread_count(conn)
        playlist = await queries.create_playlist(
            conn, "Removed title", f"removed-{uuid4().hex}"
        )
        old_id = await error_journal.record_terminal(
            conn,
            event_id=uuid4(),
            report=old,
            playlist_id=playlist,
        )
        current_id = await error_journal.record_failure(
            conn,
            report=newest,
            event_id=uuid4(),
            **scope,
        )
        ids.update((old_id, current_id))
        await conn.execute("DELETE FROM playlists WHERE id = $1", playlist)

    before_mark = unread_before + 2
    after_mark = unread_before + 1
    async with _client(authenticated=True) as client:
        page = await client.get("/error-journal")
        count = await client.get("/error-journal/unread")
        assert page.status_code == count.status_code == 200
        assert (
            page.headers["cache-control"]
            == count.headers["cache-control"]
            == "no-store"
        )
        assert count.json() == {"unread": before_mark}
        assert page.text.index(str(current_id)) < page.text.index(str(old_id))
        assert f"New errors — {before_mark}" in page.text
        assert old.render("en", screen=ReportScreen.JOURNAL) in unescape(page.text)
        assert "Removed title" not in page.text

        rejected = await client.post(f"/error-journal/{current_id}/read")
        foreign = await client.post(
            f"/error-journal/{current_id}/read",
            headers={"Origin": "https://elsewhere.test"},
        )
        assert rejected.status_code == foreign.status_code == 403
        wrong_port = await client.post(
            f"/error-journal/{current_id}/read",
            headers={"Origin": "https://testserver:444"},
        )
        assert wrong_port.status_code == 403
        assert (await client.get("/error-journal/unread")).json() == {
            "unread": before_mark
        }

        headers = {
            "X-Forwarded-Host": f"{ADMIN_FQDN}:8443",
            "X-Forwarded-Proto": "https",
            "Origin": f"https://{ADMIN_FQDN}:8443",
        }
        marked = await client.post(f"/error-journal/{current_id}/read", headers=headers)
        assert marked.status_code == 200 and marked.json() == {"unread": after_mark}
        assert marked.headers["cache-control"] == "no-store"
        async with pool.acquire() as conn:
            read_at = await conn.fetchval(
                "SELECT read_at FROM error_incidents WHERE id = $1",
                current_id,
            )
        repeat = await client.post(f"/error-journal/{current_id}/read", headers=headers)
        assert repeat.json() == {"unread": after_mark}
        missing = await client.post(f"/error-journal/{uuid4()}/read", headers=headers)
        assert missing.status_code == 404

        async with pool.acquire() as conn:
            assert (
                await conn.fetchval(
                    "SELECT read_at FROM error_incidents WHERE id = $1",
                    current_id,
                )
                == read_at
            )
            assert (
                await error_journal.record_failure(
                    conn,
                    report=newest,
                    event_id=uuid4(),
                    **scope,
                )
                == current_id
            )

        russian = await client.get(
            "/error-journal", headers={"Cookie": "mytube_lang=ru"}
        )
        assert russian.text.index(str(old_id)) < russian.text.index(str(current_id))
        for label in (
            "Журнал ошибок",
            "Число сбоев — 2",
            "Первый сбой",
            "Последний сбой",
        ):
            assert label in russian.text
        assert f"Новые ошибки — {after_mark}" in russian.text

        async with pool.acquire() as conn:
            recovered_at = now + timedelta(seconds=3)
            await error_journal.record_recovery(
                conn,
                occurred_at=recovered_at,
                event_id=uuid4(),
                **scope,
            )
            newest_id = await error_journal.record_failure(
                conn,
                event_id=uuid4(),
                **scope,
                report=build_report(
                    reason_key="diagnostic.reaper",
                    stage=ErrorStage.REAPER,
                    occurred_at=recovered_at + timedelta(seconds=1),
                ),
            )
            ids.add(newest_id)
        last_page = await client.get("/error-journal")
        assert last_page.text.index(str(newest_id)) < last_page.text.index(str(old_id))
        assert f"New errors — {before_mark}" in last_page.text


async def test_anonymous_cannot_open_journal_count_or_mutation(operator_present):
    async with _client() as client:
        for path in ("/error-journal", "/error-journal/unread"):
            result = await client.get(path)
            assert result.status_code == 302
            assert result.headers["location"].startswith("/login")
        result = await client.post(
            f"/error-journal/{uuid4()}/read",
            headers={"Origin": _ORIGIN},
        )
        assert result.status_code == 302
        assert result.headers["location"] == "/login"
