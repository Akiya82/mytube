"""Render uncaught errors on operator-facing pages without exposing request data."""

import asyncio
import logging
from datetime import datetime, timezone
from html import escape
from uuid import uuid4

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse

from orchestrator.auth import ACQUIRE_TIMEOUT_SECONDS
from orchestrator.db import error_journal
from orchestrator.error_reports import ErrorStage, ReportScreen, build_report
from orchestrator.web.templates import render, resolve_lang, translator

_INTERFACE_PATHS = frozenset(
    {
        "/",
        "/login",
        "/setup",
        "/logout",
        "/add",
        "/library",
        "/playlists",
        "/error-journal",
    }
)
_INTERFACE_PREFIXES = ("/add/", "/add-folder/", "/library/", "/playlists/", "/check/")
_HEADERS = {"Cache-Control": "no-store"}
logger = logging.getLogger(__name__)


def _is_interface_request(request: Request) -> bool:
    path = request.scope["path"]
    if path not in _INTERFACE_PATHS and not path.startswith(_INTERFACE_PREFIXES):
        return False
    if (
        path.endswith("/row")
        and path.startswith(("/library/", "/playlists/"))
        or request.headers.get("x-mytube-retry") == "fragment"
    ):
        return False
    accepted = {
        entry.split(";", 1)[0].strip().lower()
        for entry in request.headers.get("accept", "*/*").split(",")
    }
    if "application/json" in accepted and "text/html" not in accepted:
        return False
    return bool(accepted & {"*/*", "text/*", "text/html"})


def _static_error(request: Request, error_id: str) -> HTMLResponse:
    lang = resolve_lang(request)
    label = escape(translator(lang)("interface_error.identifier").format(id=error_id))
    return HTMLResponse(
        f'<!doctype html><html lang="{lang}"><meta charset="utf-8">'
        f"<title>{label}</title><main><p>{label}</p></main></html>",
        status_code=500,
        headers=_HEADERS,
    )


async def interface_error_boundary(request: Request, call_next):
    if not _is_interface_request(request):
        return await call_next(request)
    try:
        return await call_next(request)
    except HTTPException:
        raise
    except Exception:
        error_id = uuid4()
        logger.error("Unhandled interface error %s", error_id)
        if getattr(request.state, "operator_id", None) is None:
            return _static_error(request, str(error_id))

    try:
        report = build_report(
            reason_key="diagnostic.interface",
            stage=ErrorStage.INTERFACE,
            occurred_at=datetime.now(timezone.utc),
        )
        async with asyncio.timeout(ACQUIRE_TIMEOUT_SECONDS):
            async with request.app.state.db_pool.acquire() as conn:
                await error_journal.record_terminal(
                    conn, event_id=error_id, report=report
                )
        lang = resolve_lang(request)
        response = render(
            request,
            "interface_error.html",
            status_code=500,
            error_id=str(error_id),
            error_report_view={
                "incident_id": str(error_id),
                "body": report.render(lang),
                "copy": report.render(lang, screen=ReportScreen.ERROR_PAGE),
            },
            minimal_header=True,
            current_url="/library",
        )
    except Exception:
        logger.warning("Could not present interface error %s", error_id)
        return _static_error(request, str(error_id))
    response.headers.update(_HEADERS)
    return response
