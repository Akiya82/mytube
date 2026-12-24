import re
from datetime import datetime, timezone
from html import unescape
from uuid import uuid4

import httpx
import pytest
from fastapi import APIRouter, HTTPException

from orchestrator import auth
from orchestrator.config import get_settings
from orchestrator.db import error_journal, queries
from orchestrator.error_reports import ErrorStage, ReportScreen, build_report
from orchestrator.main import app
from orchestrator.web import error_boundary

_PATH = "/library/test-only-exception"
_CANARY = "<script>exception-canary()</script> https://storage.test/path?sig=private"
_ERROR_ID = re.compile(r"(?:Error ID|Идентификатор ошибки) ([0-9a-f-]{36})")


@pytest.fixture(autouse=True)
def clear_settings(settings):
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def failing_routes(monkeypatch):
    router = APIRouter()

    async def failing():
        raise RuntimeError(_CANARY)

    for path in (
        _PATH,
        "/login",
        "/worker/test-only-exception",
        "/v/test-only-exception",
    ):
        router.add_api_route(path, failing)

    @router.get("/library/test-handled-error")
    async def handled():
        raise HTTPException(418, "handled response")

    monkeypatch.setattr(app.router, "routes", router.routes + app.router.routes)


@pytest.fixture
async def sessions(app_pool, auth_tables, raw_conn):
    operator = uuid4()
    password_hash = "fixture"
    await queries.create_operator(raw_conn, operator, "operator", password_hash)
    cookies = []
    for lifetime in (auth.SESSION_LIFETIME_SECONDS, 60):
        token = uuid4().hex
        token_hash = auth.hash_session_token(token)
        assert await queries.create_session(
            raw_conn, token_hash, operator, lifetime, password_hash
        )
        cookies.append({auth.SESSION_COOKIE_NAME: token, "mytube_lang": "ru"})
    await raw_conn.execute(
        "UPDATE sessions SET expires_at = now() - interval '1 minute' WHERE token_hash = $1",
        token_hash,
    )
    saved = []
    yield cookies[0], cookies[1], saved
    await raw_conn.execute(
        "DELETE FROM error_incidents WHERE terminal_event_id = ANY($1)", saved
    )


def _client(cookies=None):
    return httpx.AsyncClient(
        base_url="https://testserver",
        cookies=cookies,
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
    )


def _correlation_id(response):
    assert response.status_code == 500
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-type"].startswith("text/html")
    match = _ERROR_ID.search(response.text)
    assert match is not None
    assert "exception-canary" not in response.text
    assert "storage.test" not in response.text
    return match[1]


def _assert_id_only(response):
    error_id = _correlation_id(response)
    assert "<a" not in response.text
    assert "<script" not in response.text
    assert "data-copy" not in response.text
    assert "Could not load the page" not in response.text
    assert "Не удалось открыть страницу" not in response.text
    return error_id


@pytest.mark.integration
async def test_validated_session_receives_persisted_safe_error_and_copy(
    failing_routes,
    sessions,
    raw_conn,
    caplog,
):
    live, _, saved = sessions
    async with _client(live) as client:
        page = await client.get(
            _PATH + "?token=query-canary",
            headers={"X-Test": "header-canary"},
        )
    error_id = _correlation_id(page)
    saved.append(error_id)
    assert "Не удалось открыть страницу" in page.text
    assert "Открыть Библиотеку" in page.text
    assert "query-canary" not in page.text + caplog.text
    assert "header-canary" not in page.text + caplog.text
    assert "exception-canary" not in caplog.text
    assert error_id in caplog.text
    row = await raw_conn.fetchrow(
        "SELECT report FROM error_incidents WHERE terminal_event_id = $1",
        error_id,
    )
    report = error_journal.read_report(row)
    assert report.render("ru") in unescape(page.text)
    assert report.render("ru", screen=ReportScreen.ERROR_PAGE) in unescape(page.text)


@pytest.mark.integration
async def test_missing_and_expired_sessions_have_no_public_error_details(
    failing_routes,
    sessions,
    raw_conn,
):
    _, expired, _ = sessions
    async with _client(expired) as client:
        redirected = await client.get(_PATH)
        assert redirected.status_code == 302
        assert "expired=1" in redirected.headers["location"]
        expired_id = _assert_id_only(await client.get("/login"))
    async with _client() as client:
        redirected = await client.get(_PATH)
        assert redirected.status_code == 302
        assert "expired=1" not in redirected.headers["location"]
        missing_id = _assert_id_only(await client.get("/login"))
    assert expired_id != missing_id
    assert (
        await raw_conn.fetchval(
            "SELECT count(*) FROM error_incidents WHERE terminal_event_id = ANY($1)",
            [expired_id, missing_id],
        )
        == 0
    )


@pytest.mark.integration
@pytest.mark.parametrize("dependency", ["storage", "renderer"])
async def test_error_page_fails_closed_when_dependency_fails(
    dependency,
    failing_routes,
    sessions,
    raw_conn,
    monkeypatch,
):
    live, _, saved = sessions
    if dependency == "storage":

        async def fail_write(*args, **kwargs):
            raise RuntimeError(_CANARY)

        monkeypatch.setattr(error_journal, "record_terminal", fail_write)
    else:

        def fail_render(*args, **kwargs):
            raise RuntimeError(_CANARY)

        monkeypatch.setattr(error_boundary, "render", fail_render)
    async with _client(live) as client:
        error_id = _assert_id_only(await client.get(_PATH))
    saved.append(error_id)
    assert await raw_conn.fetchval(
        "SELECT count(*) FROM error_incidents WHERE terminal_event_id = $1",
        error_id,
    ) == int(dependency == "renderer")


async def test_noninterface_and_handled_errors_keep_their_contract(
    failing_routes, signed_in
):
    async with _client() as client:
        for path, headers in (
            ("/worker/test-only-exception", {}),
            ("/v/test-only-exception", {}),
            (_PATH, {"Accept": "application/json"}),
            (_PATH, {"X-MyTube-Retry": "fragment"}),
        ):
            response = await client.get(path, headers=headers)
            assert response.status_code == 500
            assert response.text == "Internal Server Error"
        handled = await client.get("/library/test-handled-error")
        assert handled.status_code == 418
        assert handled.json() == {"detail": "handled response"}


@pytest.mark.integration
async def test_journal_json_failures_keep_default_response_and_rollback(
    sessions,
    raw_conn,
    monkeypatch,
):
    live, _, saved = sessions
    event_id = str(uuid4())
    report = build_report(
        reason_key="diagnostic.backup",
        stage=ErrorStage.BACKUP,
        occurred_at=datetime.now(timezone.utc),
    )
    incident_id = await error_journal.record_terminal(
        raw_conn, event_id=event_id, report=report
    )
    saved.append(event_id)

    async def fail_count(conn):
        raise RuntimeError(_CANARY)

    monkeypatch.setattr(error_journal, "unread_count", fail_count)
    async with _client(live) as client:
        for response in (
            await client.get("/error-journal/unread"),
            await client.post(
                f"/error-journal/{incident_id}/read",
                headers={"Origin": "https://testserver"},
            ),
        ):
            assert response.status_code == 500
            assert response.text == "Internal Server Error"
        health = await client.get("/healthz")
        assert health.status_code == 200 and health.json() == {"status": "ok"}
    assert (
        await raw_conn.fetchval(
            "SELECT read_at FROM error_incidents WHERE id = $1",
            incident_id,
        )
        is None
    )
