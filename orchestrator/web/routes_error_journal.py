"""Operator journal and single-incident read acknowledgement."""

from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from orchestrator.auth import ACQUIRE_TIMEOUT_SECONDS
from orchestrator.db import error_journal
from orchestrator.error_reports import ReportScreen
from orchestrator.web.templates import render, resolve_lang

_NO_STORE = {"Cache-Control": "no-store"}


async def _require_operator(request: Request) -> None:
    if getattr(request.state, "operator_id", None) is None:
        raise HTTPException(401, headers=_NO_STORE)


router = APIRouter(prefix="/error-journal", dependencies=[Depends(_require_operator)])


def _origin_tuple(value: str) -> tuple[str, str, int] | None:
    address = urlsplit(value)
    if (
        address.scheme not in ("http", "https")
        or not address.hostname
        or address.username is not None
        or address.path
        or address.query
        or address.fragment
    ):
        return None
    port = address.port
    if port is None:
        port = 443 if address.scheme == "https" else 80
    return address.scheme, address.hostname, port


def _same_origin(request: Request) -> bool:
    origin = request.headers.get("origin", "")
    forwarded_host = request.headers.get("x-forwarded-host")
    authority = request.headers.get("host", "")
    scheme = request.url.scheme
    if forwarded_host:
        authority = forwarded_host.split(",", 1)[0].strip()
        scheme = (
            request.headers.get("x-forwarded-proto", scheme).split(",", 1)[0].strip()
        )
    try:
        current = _origin_tuple(f"{scheme}://{authority}")
        return current is not None and current == _origin_tuple(origin)
    except ValueError:
        return False


@router.get("")
async def journal_page(request: Request):
    pool = request.app.state.db_pool
    async with pool.acquire(timeout=ACQUIRE_TIMEOUT_SECONDS) as conn:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            recent = await error_journal.recent(conn)
            unread = await error_journal.unread_count(conn)
    lang = resolve_lang(request)
    groups = {"new": [], "read": []}
    for row in recent:
        report = error_journal.read_report(row)
        groups["read" if row["read_at"] else "new"].append(
            {
                "incident_id": row["id"],
                "reason": report.reason_text(lang),
                "source": report.stage_text(lang),
                "body": report.render(lang),
                "copy": report.render(lang, screen=ReportScreen.JOURNAL),
                "first_at": row["first_at"],
                "last_at": row["last_at"],
                "repeat_count": row["repeat_count"],
            }
        )
    response = render(
        request,
        "error_journal.html",
        groups=groups,
        journal_unread=unread,
        current_url="/error-journal",
    )
    response.headers.update(_NO_STORE)
    return response


@router.get("/unread")
async def journal_unread(request: Request):
    async with request.app.state.db_pool.acquire(
        timeout=ACQUIRE_TIMEOUT_SECONDS
    ) as conn:
        unread = await error_journal.unread_count(conn)
    return JSONResponse({"unread": unread}, headers=_NO_STORE)


@router.post("/{incident_id}/read")
async def mark_incident_read(request: Request, incident_id: UUID):
    if not _same_origin(request):
        raise HTTPException(403, headers=_NO_STORE)
    async with request.app.state.db_pool.acquire(
        timeout=ACQUIRE_TIMEOUT_SECONDS
    ) as conn:
        async with conn.transaction():
            if not await error_journal.mark_read(conn, incident_id):
                raise HTTPException(404, headers=_NO_STORE)
            unread = await error_journal.unread_count(conn)
    return JSONResponse({"unread": unread}, headers=_NO_STORE)
