"""POST of the add form and the Library screen.

`POST /add/{path:path}` is the confirm action the add form submits to
(`orchestrator/web/templates/add_form.html`): it writes the 'preparing'
row and a queued `remux` job row in one transaction and returns
immediately -- the actual remux/upload work happens in the background,
claimed off the durable `jobs` table by
`orchestrator.media.queue.run_add_consumer`, started in
`orchestrator.main`'s lifespan.

There is deliberately no `confirm_duplicate` form field: a duplicate
source path is disclosed by the share listing's chip and the add form's
banner and is not blocked, so this route never looks for one -- a route
that required a field no template produces would make adding a duplicate
unreachable through the interface while a test that posts the field by
hand would pass for nothing.

The rest of this module is the Library screen: `GET /library` (the
full page), `GET /library/{id}/row` (the same row partial, polled every 4
seconds by `static/app.js` for an in-progress title), `GET
/poster/{edition_id}` (the poster frame, served through the orchestrator
rather than edge -- see that route's own docstring for why), and `POST
/library/{id}/dismiss` (hard-deletes a failed title and frees its slug).

Also here: `GET`/`POST /library/{id}/rename` (drives the same
`plan_slug`/`rename_slug` pair the CLI's own `_rename` uses, so the old
address stays in slug_history exactly as it always has), `POST
/library/{id}/delete`, `/undo` and `/purge` (the grace window `reaper.py`
already runs, reachable from both ends), and `GET /check/{slug}` (a video
element pointed at the public address, not a direct storage URL, so this
page proves the whole delivery chain rather than just that a file exists
somewhere).

Every blocking call here -- the share probe, the source stat behind the
Working estimate, the bucket listing behind the usage figure, the poster
GET, and the object deletes -- goes through `asyncio.to_thread`, for the
reason `orchestrator.media.queue`'s docstring states in full: they share
an event loop with `GET /v/{slug}` and `/healthz`, and a bucket
enumeration on a cold cache run bare stops both for its whole duration.
"""

import asyncio
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated

from botocore.exceptions import ClientError
from fastapi import APIRouter, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from mytube_media import compat
from mytube_media.compat import ProbeError, audio_tracks, external_audio_track, probe
from mytube_media.share import ShareEscape, relative_to_root, safe_join
from mytube_media.stereo3d import LAYOUTS as STEREO_LAYOUTS
from orchestrator.config import get_settings
from orchestrator.db import error_journal, queries
from orchestrator.error_reports import ErrorStage, ReportScreen, build_report
from orchestrator.language import resolve_track_kind
from orchestrator.media.add import (
    AudioChoiceRefused,
    EditionSlugTaken,
    SlugPlan,
    SubtitleChoiceRefused,
    embedded_subtitle_kind,
    parse_audio_choice,
    parse_subtitle_choice,
    plan_edition_slug,
    plan_slug,
    required_free_bytes,
)
from orchestrator.reaper import reap_once
from orchestrator.slugs import EditionSlugRefused, SlugError
from orchestrator.storage import (
    delete_object,
    get_object_bytes,
    reconcile,
    storage_usage,
)
from orchestrator.web.routes_episodes import cancel_never_active_episode
from orchestrator.web.routes_share import (
    _folder_segments_relative_to,
    _href,
    _render_add_form,
    _resolve_share_path,
    _unreachable_response,
)
from orchestrator.web.templates import (
    humanize_seconds,
    render,
    resolve_lang,
    translator,
)


def _resolve_signs_only(source: Path, subtitle_target: Path) -> bool | None:
    """The first folder token between the source and the chosen external
    subtitle file that resolves to signs-only or full, or `None` when
    nothing in the path resolves either word -- the exact same resolution
    `routes_share._render_add_form` already applies when it draws the
    caption for this same file, re-run here because the route validates
    the choice fresh rather than trusting what the form last rendered.
    """
    folder_segments = _folder_segments_relative_to(source, subtitle_target)
    for token in folder_segments:
        kind = resolve_track_kind(token)
        if kind in ("signs_only", "full"):
            return kind == "signs_only"
    return None


def _parse_optional_uuid(value: str) -> uuid.UUID | None:
    """A `target_title_id`/`target_episode_id` hidden field, re-derived and
    re-validated on every submission -- an empty, malformed, or
    otherwise untrustworthy value is simply "not naming a target", never
    an error the operator sees; the branch that reads it falls back to
    the new-title path exactly as if the field had never been present.
    """
    value = (value or "").strip()
    if not value:
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def _parse_episode_number(value: str) -> int | None:
    """Episode numbers stay integers. `None` for a blank field (blank
    means add as a standalone title) or anything not a plain
    non-negative integer -- never a guess, never a raise.
    """
    value = (value or "").strip()
    if not value or not value.isdigit():
        return None
    return int(value)


router = APIRouter()

# The sort fallback library_route uses for a merged row missing
# created_at -- see that route's own docstring.
_EPOCH_FALLBACK = datetime.min.replace(tzinfo=timezone.utc)


async def convert_estimate_seconds(conn, duration_seconds, settings) -> float | None:
    """The pre-start time estimate: source duration divided by the
    median realtime factor of recent finished conversions, falling back
    to the configured constant when no conversion has finished yet. A
    median, not a mean -- one pathological source must not poison the
    estimate for weeks. Reads through `queries.median_realtime_factor`
    rather than any SQL of its own, since the query module is what owns
    this table; this function exists so both the GET-rendered
    form (`routes_share._render_add_form`) and this route's own
    free-space precheck compute the estimate identically instead of two
    slightly different formulas drifting apart.
    """
    if not duration_seconds:
        return None
    factor = await queries.median_realtime_factor(conn, kind="transcode")
    if not factor:
        factor = settings.transcode_estimate_realtime_factor
    if not factor:
        return None
    return duration_seconds / factor


@router.post("/add/{path:path}")
async def add_confirm_route(
    request: Request,
    path: str,
    name: str = Form(""),
    slug: str = Form(""),
    audio_choice: str = Form(...),
    audio_mode: str | None = Form(None),
    audio_mode_form: str | None = Form(None),
    validate_audio: str | None = Form(None),
    stereo_layout: str = Form("2d"),
    subtitle_choice: str = Form("none"),
    subtitle_manual_path: str = Form(""),
    confirm_reuse: str = Form("false"),
    confirm_add_anyway: str = Form("false"),
    episode_number: str = Form(""),
    target_title_id: str = Form(""),
    target_episode_id: str = Form(""),
    edition_slug: str = Form(""),
    make_default: str | None = Form(None),
    add: str | None = Form(None),
    convert: str | None = Form(None),
):
    """Three branches, decided by the form's own target fields, re-derived
    and re-validated server-side, never trusted from the page that
    opened: naming a real, currently-free episode number of an existing
    title attaches a new episode to it; naming a real episode adds a new
    edition to it; naming neither takes the new-title branch, which
    claims `episode_number` (1 when blank) for its own single episode.

    Within whichever branch runs, `add`/`convert` (the two buttons' own
    `name`) decides remux vs transcode -- a POST naming neither takes
    the as-is branch.
    """
    settings = get_settings()
    root = Path(settings.share_root)
    is_convert = convert is not None
    if audio_mode is not None and audio_mode not in compat.AUDIO_MODES:
        return _unreachable_response(request, status_code=400)
    if (
        audio_mode_form
        and validate_audio is None
        and (audio_mode is None or (add is None) == (convert is None))
    ):
        return _unreachable_response(request, status_code=400)

    # `rel_path` is the identity the "already added" chip and the
    # duplicate-detection query both key on -- derived from the validated
    # target, never the raw request segment (see share.relative_to_root).
    try:
        target, rel_path, is_file = await _resolve_share_path(root, path)
    except ShareEscape:
        return _unreachable_response(request, status_code=400)

    if not is_file:
        return _unreachable_response(request, status_code=400)

    target_title_uuid = _parse_optional_uuid(target_title_id)
    target_episode_uuid = _parse_optional_uuid(target_episode_id)
    parsed_episode_number = _parse_episode_number(episode_number)
    make_default_when_ready = make_default is not None

    # Which of the three branches this submission is: an edition target
    # takes priority over an attach target over the plain new-title path
    # -- the same priority the form's own mutually-exclusive banner states
    # already render in (routes_share._render_add_form).
    is_edition = target_episode_uuid is not None
    is_attach = not is_edition and target_title_uuid is not None

    clean_name = ""
    if not is_edition and not is_attach:
        clean_name = name.strip()
        if not clean_name:
            return _unreachable_response(request, status_code=400)

    # The compound audio choice is re-derived from the form on every
    # submission, never trusted from an earlier page render -- a
    # submission bypassing the page's own controls gets exactly the same
    # scrutiny a normal one does.
    try:
        audio_kind, audio_index, audio_rel_path = parse_audio_choice(audio_choice)
    except AudioChoiceRefused:
        return _unreachable_response(request, status_code=400)

    if stereo_layout not in STEREO_LAYOUTS:
        return _unreachable_response(request, status_code=400)

    # Re-probed here, not trusted from the form that opened the page: the
    # embedded audio index and the subtitle choice both end up as ffmpeg
    # stream selectors, so both are checked against the file as it is
    # right now, not as it was when the form drew.
    try:
        probe_json = await asyncio.to_thread(probe, target)
    except ProbeError:
        return _unreachable_response(request, status_code=400)

    external_audio_rel_path: str | None = None
    if audio_kind == "embedded":
        tracks = audio_tracks(probe_json)
        selected = next((t for t in tracks if t.index == audio_index), None)
        if selected is None:
            return _unreachable_response(request, status_code=400)
        audio_channels = selected.channels
    else:
        # An external audio choice is contained against the share root the
        # same way an external subtitle choice already is, and must exist
        # right now -- a missing or out-of-bounds choice fails the request
        # with its own refusal, never a silent fall back to the
        # embedded track, since the operator specifically asked for the
        # dub (add.audio_choice.missing / add.audio_choice.outside_share).
        try:
            audio_target = safe_join(root, audio_rel_path)
        except ShareEscape:
            return _unreachable_response(request, status_code=400)
        exists = await asyncio.to_thread(audio_target.is_file)
        if not exists:
            return _unreachable_response(request, status_code=400)
        try:
            probed_external = await asyncio.to_thread(
                external_audio_track, audio_target
            )
        except ProbeError:
            return _unreachable_response(request, status_code=400)
        external_audio_rel_path = relative_to_root(root, audio_target)
        audio_index = None
        selected = probed_external
        audio_channels = selected.channels

    resolved_audio_mode = audio_mode or compat.default_audio_mode(selected)
    refusal = compat.copy_refusal(selected) if resolved_audio_mode == "copy" else None
    if validate_audio is not None or refusal:
        return await _render_add_form(
            request,
            target,
            rel_path,
            submitted=await request.form(),
            selected_audio=selected,
            audio_mode_error=refusal,
            status_code=400 if refusal and validate_audio is None else 200,
        )

    if audio_mode_form and not is_convert:
        verdict = compat.analyze(probe_json, selected_audio_index=audio_index)
        if not verdict.eligible:
            return _unreachable_response(request, status_code=400)
        direct = (
            resolved_audio_mode == "copy"
            and external_audio_rel_path is None
            and await asyncio.to_thread(compat.moov_before_mdat, target)
            and compat.can_upload_audio_copy(
                probe_json, selected.index, moov_first=True
            )
        )
        source_size = (
            verdict.size_bytes or (await asyncio.to_thread(target.stat)).st_size
        )
        free = (await asyncio.to_thread(shutil.disk_usage, settings.work_dir)).free
        if free < required_free_bytes(source_size, already_correct=direct):
            return await _render_add_form(
                request,
                target,
                rel_path,
                submitted=await request.form(),
                selected_audio=selected,
                audio_mode_error="reason.storage_full",
                status_code=400,
            )

    clean_subtitle_kind = "none"
    clean_subtitle_stream_index: int | None = None
    clean_subtitle_path: str | None = None
    subtitle_signs_only: bool | None = None

    if is_convert:
        try:
            raw_kind, raw_stream_index, raw_path = parse_subtitle_choice(
                subtitle_choice,
                manual_path=subtitle_manual_path.strip(),
                rel_path=rel_path,
            )
        except SubtitleChoiceRefused:
            return _unreachable_response(request, status_code=400)

        # A stereo source refuses a burn-in outright -- a job that
        # will refuse itself minutes later on a shared card is a waste of
        # the operator's time and the card's, so this is checked before
        # anything is queued, not left to the converter to discover.
        if stereo_layout != "2d" and raw_kind != "none":
            return _unreachable_response(request, status_code=400)

        if raw_kind == "embedded":
            embedded_kind = embedded_subtitle_kind(probe_json, raw_stream_index)
            if embedded_kind is None:
                return _unreachable_response(request, status_code=400)
            clean_subtitle_kind = embedded_kind
            clean_subtitle_stream_index = raw_stream_index
        elif raw_kind == "external":
            try:
                subtitle_target = safe_join(root, raw_path)
            except ShareEscape:
                return _unreachable_response(request, status_code=400)
            exists = await asyncio.to_thread(subtitle_target.is_file)
            if not exists:
                return _unreachable_response(request, status_code=400)
            clean_subtitle_kind = "external"
            clean_subtitle_path = relative_to_root(root, subtitle_target)
            # The editions.subtitle_burned_signs_only column is
            # written below, once the edition exists, only when a folder
            # token between the source and this file actually resolved
            # one of the two words -- left unset (NULL) otherwise, since
            # unknown and known-false are different facts.
            subtitle_signs_only = _resolve_signs_only(target, subtitle_target)
        else:
            clean_subtitle_kind = "none"

    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        async with conn.transaction():
            # The advisory lock has to be taken before any of the three
            # branches below reads what is taken -- see
            # create_title_with_edition's own docstring for the race this
            # closes and why the lock alone, taken inside that function,
            # would not be enough. attach_episode_to_title and
            # add_edition_to_episode take the identical lock for the
            # identical reason one level down (a number, an edition slug);
            # taking it once here, before branching, covers all three.
            await conn.execute(
                "SELECT pg_advisory_xact_lock($1)", queries.SLUG_CLAIM_LOCK_KEY
            )

            edition_id = uuid.uuid4()
            object_key = f"{edition_id}.mp4"
            # Both actions carry the layout selector and both store
            # what it says for the as-is branch -- a file that arrives
            # already stereo-compatible takes this path, and it is the one
            # that most needs the badge. The convert branch stores its own
            # layout later, once the conversion reports done (see
            # routes_worker.done_route's own set_edition_conversion_detail
            # call) -- not here, so the edition is never written twice for
            # the same fact. Applies identically to all three branches.
            edition_stereo_layout = None if is_convert else stereo_layout

            if is_edition:
                # An edition of an episode the operator already
                # named (this page's own confirm-gate CTA, or a deep link
                # from the library's own "Add edition" action).
                edition_target = await queries.episode_with_title(
                    conn, target_episode_uuid
                )
                if edition_target is None:
                    return _unreachable_response(request, status_code=400)
                try:
                    chosen_edition_slug = await plan_edition_slug(
                        conn, target_episode_uuid, edition_slug
                    )
                except (SlugError, EditionSlugRefused, EditionSlugTaken):
                    return _unreachable_response(request, status_code=400)
                try:
                    await queries.add_edition_to_episode(
                        conn,
                        target_episode_uuid,
                        chosen_edition_slug,
                        edition_id,
                        object_key,
                        status="preparing",
                        source_path=rel_path,
                        audio_stream_index=audio_index,
                        audio_channels=audio_channels,
                        stereo_layout=edition_stereo_layout,
                    )
                except LookupError:
                    return _unreachable_response(request, status_code=400)
                title_id = edition_target["title_id"]

            elif is_attach:
                # A new episode of an existing title, at the number
                # the operator confirmed (or typed by hand) -- re-derived
                # from the form field, never trusted from an earlier page
                # render.
                if parsed_episode_number is None:
                    return _unreachable_response(request, status_code=400)
                try:
                    await queries.attach_episode_to_title(
                        conn,
                        target_title_uuid,
                        parsed_episode_number,
                        edition_id,
                        object_key,
                        status="preparing",
                        source_path=rel_path,
                        audio_stream_index=audio_index,
                        audio_channels=audio_channels,
                        stereo_layout=edition_stereo_layout,
                    )
                except (LookupError, queries.EpisodeNumberTaken):
                    return _unreachable_response(request, status_code=400)
                title_id = target_title_uuid

            else:
                # The number a lone numbered file carries rides straight
                # through to create_title_with_edition, which claims it in
                # the same transaction -- no second number claim here.
                try:
                    slug_plan: SlugPlan = await plan_slug(
                        conn, clean_name, explicit_slug=slug
                    )
                except SlugError:
                    return _unreachable_response(request, status_code=400)

                if slug_plan.is_tombstone and confirm_reuse != "true":
                    # The form's primary button is disabled until "Reuse
                    # this address" is clicked (a GET reload, see
                    # routes_share.py); a POST that arrives without that
                    # confirmation is either a stale form or a direct
                    # request bypassing the UI, and is refused the same way
                    # the CLI's --reuse-slug refuses it.
                    return _unreachable_response(request, status_code=400)

                # The second-edition gate, enforced here too -- a form
                # can be submitted with no page's own control at all, and
                # this is the check that actually decides. Only fires when
                # the existing edition's own kind is known and differs from
                # the action about to be taken; a title created without any
                # job (edition_kind None) is not treated as a mismatch. The
                # edition branch above supersedes this gate on the page
                # itself (an exact match is always offered as an edition),
                # but the check stays here, unreachable from the current
                # UI, as a defensive re-check against a submission
                # bypassing the page entirely.
                existing_rows = await queries.editions_by_source_paths(conn, [rel_path])
                existing = existing_rows[0] if existing_rows else None
                actioned_kind = "transcode" if is_convert else "remux"
                if (
                    existing is not None
                    and existing["edition_kind"] is not None
                    and existing["edition_kind"] != actioned_kind
                    and confirm_add_anyway != "true"
                ):
                    return _unreachable_response(request, status_code=400)

                title_id = await queries.create_title_with_edition(
                    conn,
                    clean_name,
                    slug_plan.chosen,
                    edition_id,
                    object_key,
                    status="preparing",
                    source_path=rel_path,
                    audio_stream_index=audio_index,
                    audio_channels=audio_channels,
                    stereo_layout=edition_stereo_layout,
                    number=parsed_episode_number
                    if parsed_episode_number is not None
                    else 1,
                )

            if subtitle_signs_only is not None:
                await queries.set_edition_subtitle_signs_only(
                    conn, edition_id, subtitle_signs_only
                )

            # The row is written and the response returns before the
            # actual work happens -- the durable `jobs` table row
            # is what the matching consumer claims, not an in-memory
            # handle. Inserted inside the same transaction as the
            # title/episode/edition themselves, so a crash between the two
            # can never leave a 'preparing' row with nothing queued to
            # work it. `make_default_when_ready` is stored, never
            # applied here -- the pointer only moves once the job's own
            # terminal write finds this edition actually ready.
            if is_convert:
                await queries.enqueue_job(
                    conn,
                    kind="transcode",
                    title_id=title_id,
                    edition_id=edition_id,
                    source_path=rel_path,
                    audio_stream_index=audio_index,
                    subtitle_kind=clean_subtitle_kind,
                    subtitle_stream_index=clean_subtitle_stream_index,
                    subtitle_path=clean_subtitle_path,
                    stereo_layout=stereo_layout,
                    external_audio_path=external_audio_rel_path,
                    make_default_when_ready=make_default_when_ready,
                    audio_mode=resolved_audio_mode,
                )
            else:
                await queries.enqueue_job(
                    conn,
                    kind="remux",
                    title_id=title_id,
                    edition_id=edition_id,
                    source_path=rel_path,
                    audio_stream_index=audio_index,
                    external_audio_path=external_audio_rel_path,
                    make_default_when_ready=make_default_when_ready,
                    audio_mode=resolved_audio_mode,
                )

    return RedirectResponse("/library", status_code=302)


async def _rename_target_row(conn, title_id):
    """The one Library row a rename can act on -- reusing `queries.library_row`
    rather than a new query, since it already has everything the rename
    form needs (title name, current slug). Only an 'active' title may be
    renamed: a title mid-flight, already failed, or already
    counting down to deletion has no address worth correcting.
    """
    row = await queries.library_row(conn, title_id)
    if row is None or row["title_status"] != "active":
        return None
    return row


@router.get("/library/{title_id}/rename")
async def rename_form_route(title_id: str, request: Request):
    try:
        parsed = uuid.UUID(title_id)
    except ValueError:
        return Response(status_code=404)

    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        row = await _rename_target_row(conn, parsed)
    if row is None:
        return Response(status_code=404)

    return render(
        request,
        "rename_form.html",
        done=False,
        title_id=parsed,
        slug=row["slug"],
        name_value=row["title_name"],
        slug_plan=None,
    )


@router.post("/library/{title_id}/rename")
async def rename_confirm_route(
    title_id: str,
    request: Request,
    name: str = Form(...),
    confirm_reuse: str = Form("false"),
):
    """Wraps the exact same `plan_slug` / `rename_slug` pair
    `cli/__main__.py`'s `_rename` already calls -- nothing about
    slug_history changes here, `rename_slug` alone still owns that. The one
    behavior `plan_slug` adds beyond the CLI's own rename (which never
    checked for a tombstone at all, see `_rename`) is that a rename onto a
    tombstoned slug gets the same explicit-confirmation gate the add
    form's `confirm_reuse` already gives the CLI's `--reuse-slug` flag,
    rather than silently getting suffixed away by collision handling.
    """
    try:
        parsed = uuid.UUID(title_id)
    except ValueError:
        return Response(status_code=404)

    clean_name = name.strip()
    if not clean_name:
        return Response(status_code=400)

    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        row = await _rename_target_row(conn, parsed)
        if row is None:
            return Response(status_code=404)
        old_slug = row["slug"]

        async with conn.transaction():
            # Same advisory lock as the add route, taken before the slug
            # plan is read -- see create_title_with_edition's docstring
            # for the race this closes.
            await conn.execute(
                "SELECT pg_advisory_xact_lock($1)", queries.SLUG_CLAIM_LOCK_KEY
            )
            try:
                slug_plan: SlugPlan = await plan_slug(conn, clean_name)
            except SlugError:
                return Response(status_code=400)

            if slug_plan.is_tombstone and confirm_reuse != "true":
                # Mirrors the add form's own gate: show the warning and a
                # "Reuse this address" confirm control, write nothing yet.
                return render(
                    request,
                    "rename_form.html",
                    done=False,
                    title_id=parsed,
                    slug=old_slug,
                    name_value=clean_name,
                    slug_plan=slug_plan,
                )

            await queries.rename_slug(conn, old_slug, slug_plan.chosen)

    return render(
        request,
        "rename_form.html",
        done=True,
        title_id=parsed,
        old_slug=old_slug,
        new_slug=slug_plan.chosen,
        similar=slug_plan.similar,
    )


def derive_job_ui(data: dict, settings, t) -> None:
    """Turn the raw job/converter columns `queries._LIBRARY_ROW_FROM` and
    `queries._PLAYLIST_ROW_FROM` already joined in into the one value the
    template dispatches on (`job_stage`) plus the small set of pre-
    formatted strings it renders.
    Mutates `data` in place; pure and synchronous, since every fact it
    needs already rode in on the one row query -- this only ever
    recombines them, never queries again (the same "one query per screen"
    reasoning that put the job/converter joins in the row query at all).

    `t` is the per-request catalog lookup `render()` builds, threaded
    down to `humanize_seconds` so the remaining-time and time-since-seen
    phrases this function pre-formats come out in the language of the
    page being rendered, not hardcoded English.

    Shared by both row kinds (`_row_context` below and
    `routes_playlists._playlist_row_context`) -- one status model, one
    place that reads it.
    """
    data["job_stage"] = None
    data["job_percent"] = 0
    data["job_remaining_text"] = ""
    data["worker_ago_text"] = ""

    if data.get("job_id") is None:
        return

    progress = data.get("job_progress_pct")
    data["job_percent"] = int(round(progress)) if progress is not None else 0
    eta = data.get("job_eta_seconds")
    data["job_remaining_text"] = humanize_seconds(eta, t) if eta is not None else ""

    # A running job with the flag set is shown cancelling regardless of
    # its own `stage` column -- nothing in this codebase writes
    # stage='cancelling' today (the consumers heartbeat 'working'/
    # 'uploading' throughout), so the flag itself is the signal.
    if data.get("job_cancel_requested") and data.get("job_status") == "running":
        data["job_stage"] = "cancelling"
        return

    db_stage = data.get("job_db_stage")
    if db_stage in ("working", "uploading", "cancelling"):
        data["job_stage"] = db_stage
        return

    # db_stage == "queued" (or an unrecognised value -- falls back the
    # same way, never a raised error over a row the operator is looking
    # at). Only a transcode job has a converter to wait on at all;
    # remux and playlist both run in-process the instant this service
    # itself claims them.
    if data.get("job_kind") != "transcode":
        data["job_stage"] = "queued"
        return

    worker_name = data.get("worker_name")
    last_seen = data.get("worker_last_seen_at")
    stale = True
    if last_seen is not None:
        elapsed = (datetime.now(timezone.utc) - last_seen).total_seconds()
        stale = elapsed > settings.converter_offline_seconds
        data["worker_ago_text"] = humanize_seconds(elapsed, t)

    if not stale and data.get("worker_status") == "waiting_for_gpu":
        data["job_stage"] = "waiting_for_gpu"
    elif stale:
        data["job_stage"] = "waiting_for_converter"
    else:
        data["job_stage"] = "queued"
    data["worker_name"] = worker_name


def derive_series_ui(data: dict) -> None:
    """Turn `library_rows`/`library_row`'s aggregate columns
    (`episode_count`, `ready_count`, `failed_count`, `job_episode_number`)
    into what the row renders for a series. Mutates `data`
    in place, the same pure/synchronous shape `derive_job_ui` already
    establishes -- every fact this needs already rode in on the one row
    query, this only ever recombines them.

    `is_series` is the one flag the template actually branches on: a
    one-episode title (a film, or any title from before series existed)
    always has `episode_count == 1` and renders exactly as a film always
    did -- nothing else this function sets is even read in that case. The
    three counts default to the film-shaped values (1/0/0) for a row from
    a stub or a pre-migration read that never populated them, rather than
    raising on a missing key the way a bare `data["episode_count"]` would.
    """
    data["episode_count"] = data.get("episode_count") or 1
    data["ready_count"] = data.get("ready_count") or 0
    data["failed_count"] = data.get("failed_count") or 0
    data["is_series"] = data["episode_count"] > 1


async def _row_context(conn, settings, row, t) -> dict:
    """One `library_rows`/`library_row` record, enriched with the one
    fact the row query cannot answer synchronously: the job/converter
    columns it already joined in, recombined into `job_stage` by
    `derive_job_ui`, and the series aggregate recombined by
    `derive_series_ui`. No further database call -- see those functions'
    own docstrings.
    """
    data = dict(row)
    derive_job_ui(data, settings, t)
    derive_series_ui(data)
    # The converted-detail line's own bitrate, formatted the same
    # way every other size on this row already is (`filesizeformat_binary`,
    # applied in the template) -- reusing that filter on bytes-per-second
    # rather than a new bits-per-second formatter. Only meaningful once a
    # conversion has actually recorded what it made (`source_codec` is set
    # only by `set_edition_conversion_detail`), and only computable when
    # both the size and the duration are known.
    data["output_bytes_per_second"] = None
    if (
        data.get("source_codec")
        and data.get("size_bytes")
        and data.get("duration_seconds")
    ):
        data["output_bytes_per_second"] = data["size_bytes"] / data["duration_seconds"]
    return data


def _group_episodes_by_title(rows, settings, t) -> dict:
    """`episodes_for_library`'s flat rows, turned into one list per title
    in the number order that query already sorted them in. Each episode
    gets its own `job_stage` (`derive_job_ui`, reused verbatim -- an
    episode's stage chip is composed from the identical six keys a
    title's own job chip already uses), `failed` (its own default
    edition's status, the fact the episode row's failed variant and the
    series summary's failed count both read), and `add_edition_href`:
    the add form's own address for this episode's default edition's
    source file, `_href` (`routes_share.py`, the exact
    percent-encoding every other share-opened address in this project
    already goes through) plus `target_episode_id` so the form opens
    already in edition mode on the same file, one click from this row.
    """
    by_title: dict = {}
    for row in rows:
        data = dict(row)
        derive_job_ui(data, settings, t)
        data["failed"] = data.get("edition_status") == "failed"
        data["add_edition_href"] = (
            _href(data.get("source_path") or "")
            + f"?target_episode_id={data['episode_id']}"
        )
        by_title.setdefault(data["title_id"], []).append(data)
    return by_title


def _group_editions_by_episode(rows) -> dict:
    """`editions_for_library`'s flat rows, turned into one list per episode
    in the creation order that query already sorted them in -- the nested
    edition disclosure's own data source. No `derive_job_ui` here: a
    non-default edition's own in-flight job is a known gap (an episode's
    stage chip is scoped to its *default* edition only), so an edition
    row never reads a job_stage at all.
    """
    by_episode: dict = {}
    for row in rows:
        data = dict(row)
        by_episode.setdefault(data["episode_id"], []).append(data)
    return by_episode


async def _attach_series_episodes(
    conn, settings, rows: list[dict], t, *, apply_default_open: bool
) -> None:
    """Fetch and attach `row["episodes"]` for every series row in `rows`
    (`derive_series_ui`'s own `is_series` flag) in the one batched
    `episodes_for_library` call this screen makes, regardless of how many
    rows are series and how many episodes any of them has. Also fetches
    and attaches `episode["editions"]` for every episode whose
    own `edition_count` is more than one, in one further batched
    `editions_for_library` call -- an episode with a single edition never
    triggers that call's own round trip, and a screen with no such episode
    at all never reaches the database for it (`editions_for_library`'s own
    empty-list short-circuit).

    `apply_default_open` decides whether `row["episode_list_default_open"]`
    is set at all -- true only for the full page's initial render. A poll
    fragment (`library_row_fragment_route`) passes `False`, so the
    `<details>` this function's caller renders never carries the `open`
    attribute on a fragment (the operator's own choice, which
    `static/app.js` already copied onto the fragment before the swap, must
    win from the first poll tick onward -- a fragment that reasserted its
    own opinion would fight that copy on every single tick).
    """
    series_title_ids = [row["title_id"] for row in rows if row.get("is_series")]
    raw_episodes = await queries.episodes_for_library(conn, series_title_ids)
    episodes_by_title = _group_episodes_by_title(raw_episodes, settings, t)
    retry_candidates = await queries.episode_retry_candidates(
        conn,
        [
            row["title_id"]
            for row in rows
            if row.get("is_series")
            and row.get("failed_count")
            and row["title_status"] != "pending_delete"
        ],
    )

    multi_edition_episode_ids = [
        episode["episode_id"]
        for episodes in episodes_by_title.values()
        for episode in episodes
        if (episode.get("edition_count") or 1) > 1
    ]
    film_edition_ids = [
        row["film_episode_id"]
        for row in rows
        if not row.get("is_series")
        and row.get("film_episode_id")
        and (row.get("film_edition_count") or 0) > 1
    ]
    raw_editions = await queries.editions_for_library(
        conn, multi_edition_episode_ids + film_edition_ids
    )
    editions_by_episode = _group_editions_by_episode(raw_editions)
    for episodes in episodes_by_title.values():
        for episode in episodes:
            episode["editions"] = editions_by_episode.get(episode["episode_id"], [])

    for row in rows:
        episodes = episodes_by_title.get(row["title_id"], [])
        row["episodes"] = episodes
        row["retry_candidates"] = retry_candidates.get(row["title_id"], [])
        retry_by_episode = {
            item.target.episode_id: item.target.choice
            for item in row["retry_candidates"]
        }
        for episode in episodes:
            episode["retry_choice"] = retry_by_episode.get(episode["episode_id"])
        film_editions = editions_by_episode.get(row.get("film_episode_id"), [])
        row["film_editions"] = film_editions
        row["film_edition_preparing"] = any(
            edition.get("edition_status") == "preparing" for edition in film_editions
        )
        if apply_default_open and row.get("is_series"):
            row["episode_list_default_open"] = any(
                ep.get("job_stage") or ep.get("failed") for ep in episodes
            )


async def attach_library_reports(
    conn, video_rows: list[dict], playlist_rows: list[dict], lang: str
) -> None:
    """Attach the current public report to each failed film, episode and playlist."""
    targets = []
    for row in video_rows:
        if row.get("title_status") == "failed" and not row.get("is_series"):
            targets.append(
                ("edition", row.get("edition_id"), row, row.get("failure_reason"))
            )
        else:
            for episode in row.get("episodes", []):
                if (
                    episode["failed"]
                    and not episode["job_stage"]
                    and episode.get("episode_status") != "pending_delete"
                ):
                    targets.append(
                        (
                            "edition",
                            episode.get("edition_id"),
                            episode,
                            episode.get("edition_failure_reason"),
                        )
                    )
    for row in playlist_rows:
        if (
            row.get("refused")
            and not row["job_stage"]
            and row.get("status") != "pending_delete"
        ):
            targets.append(
                ("playlist", row.get("playlist_id"), row, row.get("refused_reason_key"))
            )

    if not targets:
        return
    ids = {"edition": {}, "playlist": {}}
    for kind, item_id, _, _ in targets:
        if item_id is not None:
            ids[kind][item_id] = None
    failures = await error_journal.current_library_failures(
        conn, edition_ids=tuple(ids["edition"]), playlist_ids=tuple(ids["playlist"])
    )
    t = translator(lang)
    for kind, item_id, row, reason_key in targets:
        failure = failures.get((kind, item_id))
        report = failure.report if failure else None
        incident_id = (
            str(failure.incident_id) if failure and failure.incident_id else "legacy"
        )
        reason_key = reason_key or "failed.reason.unknown"
        # A legacy report can render catalog metadata safely, but it does
        # not have a persisted public version of dynamic reason parameters.
        if t(reason_key) == reason_key or "{" in t(reason_key):
            reason_key = "failed.reason.unknown"
        if failure and failure.job_id and report is None:
            incident_id = f"{failure.job_id}-{failure.attempt}"
            if failure.finished_at:
                report = build_report(
                    reason_key=reason_key,
                    stage=ErrorStage.PLAYLIST if kind == "playlist" else ErrorStage.ADD,
                    occurred_at=failure.finished_at,
                    attempt=failure.attempt,
                )
        if report is None:
            body = t(reason_key)
            copy = f"{body}\n{t('error_report.copied_from_library')}"
        else:
            body = report.render(lang)
            copy = report.render(lang, screen=ReportScreen.LIBRARY)
        row["error_report"] = {
            "incident_id": incident_id,
            "body": body,
            "copy": copy,
            "job_id": failure.job_id if failure else None,
        }


@router.get("/library")
async def library_route(request: Request):
    """The library merges two sources into one newest-first list:
    every video row from `library_rows` and every playlist row from
    `playlist_rows`, each tagged with a `kind` the row partial dispatches
    on. Sorting falls back to the earliest possible timestamp for a row
    missing `created_at` (never observed against a real database, where
    both queries always select it -- only a hand-built test stub can omit
    it) rather than raising, so one malformed row cannot take the whole
    screen down, the same tolerance this route already extends to a row's
    optional technical fields.
    """
    settings = get_settings()
    lang = resolve_lang(request)
    t = translator(lang)
    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        raw_rows = await queries.library_rows(conn)
        video_rows = [await _row_context(conn, settings, row, t) for row in raw_rows]
        for row in video_rows:
            row["kind"] = "video"
        await _attach_series_episodes(
            conn, settings, video_rows, t, apply_default_open=True
        )

        raw_playlist_rows = await queries.playlist_rows(conn)
        playlist_rows = [dict(row) for row in raw_playlist_rows]
        for row in playlist_rows:
            row["kind"] = "playlist"
            derive_job_ui(row, settings, t)

        await attach_library_reports(conn, video_rows, playlist_rows, lang)

        rows = sorted(
            [*video_rows, *playlist_rows],
            key=lambda row: row.get("created_at") or _EPOCH_FALLBACK,
            reverse=True,
        )

        referenced = await queries.referenced_objects(conn)

    # The reconciliation costs one catalog query and no extra bucket
    # enumeration -- usage.listing is the same sixty-second-cached listing
    # the used/free figure already reads (storage.storage_usage()).
    usage = await asyncio.to_thread(storage_usage)
    reconciliation = reconcile(usage.listing, referenced)

    try:
        retry_title_id = uuid.UUID(request.query_params.get("retry_title", ""))
        queued_count = int(request.query_params.get("queued", ""))
    except ValueError:
        retry_title_id, queued_count = None, 0
    for row in video_rows:
        if (
            row["title_id"] == retry_title_id
            and 0 < queued_count <= row["episode_count"]
        ):
            row["retry_result"] = t("retry_episodes.queued").format(count=queued_count)

    return render(
        request,
        "library.html",
        rows=rows,
        storage_usage=usage,
        reconciliation=reconciliation,
    )


@router.get("/library/{title_id}/row")
async def library_row_fragment_route(title_id: str, request: Request):
    """The exact row partial `library.html` includes, rendered standalone
    -- what `static/app.js` polls every 4 seconds for an in-progress row.
    Never anything but the one `<li>` element: the poller swaps
    only the row it fetched, so a page's scroll position and any other
    row's focus survive every poll.

    Never sets `episode_list_default_open` (`_attach_series_episodes`'s
    own `apply_default_open=False`): the default-open rule applies to the
    initial page render only, and the
    poller in `static/app.js` already copies the operator's own open
    state onto this fragment client-side before it ever replaces the row.
    """
    try:
        parsed = uuid.UUID(title_id)
    except ValueError:
        return Response(status_code=404)

    settings = get_settings()
    lang = resolve_lang(request)
    t = translator(lang)
    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        row = await queries.library_row(conn, parsed)
        if row is None:
            return Response(status_code=404)
        data = await _row_context(conn, settings, row, t)
        await _attach_series_episodes(
            conn, settings, [data], t, apply_default_open=False
        )
        await attach_library_reports(conn, [data], [], lang)

    return render(request, "partials/library_row.html", row=data)


@router.get("/poster/{edition_id}")
async def poster_route(edition_id: str):
    """The poster frame extracted at add time, served through the
    orchestrator rather than edge: the edge blob path is bound to the
    UUID-and-`.mp4` pattern, and widening that component to serve a
    thumbnail on a LAN-only page is not a trade worth making for a few
    tens of KB.

    The identifier is parsed as a UUID before any storage call, so this
    route can never be turned into an arbitrary-key reader -- a
    non-UUID is a 404. The object key itself is never looked up in the
    catalog: it is derived deterministically from the UUID exactly as
    `orchestrator.media.queue.process_add` names it
    (`f"{edition_id}.jpg"`), so a missing poster is simply a missing S3
    key, answered with the same 404 rather than a second existence check.
    """
    try:
        parsed = uuid.UUID(edition_id)
    except ValueError:
        return Response(status_code=404)

    try:
        data = await asyncio.to_thread(get_object_bytes, f"{parsed}.jpg")
    except ClientError:
        return Response(status_code=404)

    return Response(
        content=data,
        media_type="image/jpeg",
        # A poster is immutable once extracted (a new add gets a new
        # edition id, never the same key rewritten) -- safe to cache for a
        # year rather than re-fetched on every library render.
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


@router.post("/library/{title_id}/dismiss")
async def dismiss_route(title_id: str, request: Request):
    """Hard-delete a failed title and free its slug immediately:
    nothing was ever published under it, so there is no old link to
    protect and no confirmation to ask for.

    **Objects before rows.** `queries.failed_title_object_keys` only
    reads; the objects it names are deleted here first, and only then
    does `queries.delete_failed_title` destroy the rows that were the
    only record of those keys -- a crash between the two steps
    leaves the row there to retry dismiss against, rather than an object
    nothing can ever find again. `delete_object` on an already-absent key
    is a no-op, so a retry after a partial failure costs one extra S3
    round trip and needs no bookkeeping about which case this was.
    """
    try:
        parsed = uuid.UUID(title_id)
    except ValueError:
        return Response(status_code=404)

    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        try:
            keys = await queries.failed_title_object_keys(conn, parsed)
        except LookupError:
            return Response(status_code=404)
        except ValueError:
            # Refused: this title is not 'failed' -- nothing was deleted,
            # on either side.
            return Response(status_code=400)

        for key in keys:
            await asyncio.to_thread(delete_object, key)

        await queries.delete_failed_title(conn, parsed)

    return RedirectResponse("/library", status_code=302)


async def _cancel_never_active_title(conn, title_id) -> None:
    """The immediate half of a cancellation's hard delete: objects
    before rows, the same ordering `dismiss_route` already uses for the
    same reason. Swallows the guard's own refusal --
    called from more than one place (a queued cancel finishing on the
    spot here, a running job's cancel completing later through the
    worker/consumer/reaper paths this same function does not cover) and
    a title that has moved on (or was already removed) between the check
    and this call is not this route's problem to report.
    """
    try:
        keys = await queries.never_active_title_object_keys(conn, title_id)
    except (LookupError, ValueError):
        return
    for key in keys:
        await asyncio.to_thread(delete_object, key)
    try:
        await queries.delete_never_active_title(conn, title_id)
    except (LookupError, ValueError):
        pass


@router.post("/library/{title_id}/cancel")
async def cancel_route(title_id: str, request: Request):
    """Stop every in-flight job of this title, for every kind of work.

    A season is one job per episode, so this cancels all of them, not
    the one the row happens to show. A job still queued has no converter
    to tell, so `queries.request_job_cancel` finishes it `cancelled` on
    the spot; a running job only has its cancel flag set here and stops
    at its next heartbeat. When nothing was running the title is hard-
    deleted immediately, with no tombstone: its address never went live.
    When something was running, the episodes whose jobs stopped on the
    spot are dropped now, and the running episode waits for the consumer
    that owns it (`orchestrator.media.queue`,
    `orchestrator.web.routes_worker.cancelled_route`) or the reaper's
    stale sweep (`orchestrator.reaper.sweep_stale_jobs`) to finish the
    same hard delete once the worker confirms or gives up -- all of them
    call the identical `queries.delete_never_active_title`, so a
    cancelled title disappears the same way whichever path finishes it.
    Leaving the stopped episodes in place instead would strand the title
    in 'preparing' with nothing left to cancel should the running job
    fail on its own before it ever reads the flag.
    """
    try:
        parsed = uuid.UUID(title_id)
    except ValueError:
        return Response(status_code=404)

    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        jobs = await queries.live_jobs_for_title(conn, parsed)
        if not jobs:
            return Response(status_code=404)

        running_episodes = set()
        stopped_episodes = []
        for job in jobs:
            result = await queries.request_job_cancel(conn, job["id"])
            if result is None:
                continue
            if result["status"] == "cancelled":
                stopped_episodes.append(job["episode_id"])
            else:
                running_episodes.add(job["episode_id"])

        if not running_episodes:
            await _cancel_never_active_title(conn, parsed)
        else:
            for episode_id in dict.fromkeys(stopped_episodes):
                if episode_id not in running_episodes:
                    await cancel_never_active_episode(conn, episode_id)

    return RedirectResponse("/library", status_code=302)


def _render_retry_choices(
    request, row, candidates, *, selected=(), unavailable=(), status_code=200
):
    template = (
        "partials/retry_episodes_form.html"
        if request.headers.get("x-mytube-retry") == "fragment"
        else "retry_failed_episodes.html"
    )
    return render(
        request,
        template,
        status_code=status_code,
        title_id=row["title_id"],
        series_name=row["title_name"],
        candidates=candidates,
        selected=selected,
        unavailable=unavailable,
        stale=status_code == 409,
        in_dialog=template.startswith("partials"),
    )


@router.get("/library/{title_id}/retry")
async def retry_choices_route(title_id: str, request: Request):
    """Provide an ordinary page for operators using the selection form without scripting."""
    try:
        parsed = uuid.UUID(title_id)
    except ValueError:
        return Response(status_code=404)
    async with request.app.state.db_pool.acquire() as conn:
        row = await queries.library_row(conn, parsed)
        if row is None or (row.get("episode_count") or 1) <= 1:
            return Response(status_code=404)
        candidates = (await queries.episode_retry_candidates(conn, [parsed])).get(
            parsed, []
        )
    return _render_retry_choices(request, row, candidates)


@router.post("/library/{title_id}/retry")
async def retry_route(
    title_id: str,
    request: Request,
    episode_choice: Annotated[list[str] | None, Form()] = None,
    episode_selection: Annotated[bool, Form()] = False,
):
    """Retry a film, or fence the selected series episodes against their current attempts."""
    try:
        parsed = uuid.UUID(title_id)
    except ValueError:
        return Response(status_code=404)

    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        row = await queries.library_row(conn, parsed)
        if row is None:
            return Response(status_code=404)

        is_series = (row.get("episode_count") or 1) > 1
        if not is_series and not episode_selection and episode_choice is None:
            if row["title_status"] != "failed":
                return Response(status_code=404)
            async with conn.transaction():
                edition_id = row["edition_id"]
                last_job = await queries.last_job_for_edition(conn, edition_id)
                if last_job is None or not await queries.requeue_edition(
                    conn, edition_id
                ):
                    return Response(status_code=404)
                await queries.enqueue_job_retry(
                    conn, last_job, title_id=parsed, edition_id=edition_id
                )
            return RedirectResponse("/library", status_code=302)

        targets = []
        explicit = episode_selection or episode_choice is not None
        try:
            if not is_series:
                raise queries.EpisodeRetryStale
            if explicit:
                malformed = False
                for choice in episode_choice or []:
                    try:
                        targets.append(queries.EpisodeRetryTarget.from_choice(choice))
                    except ValueError:
                        malformed = True
                if malformed:
                    raise queries.EpisodeRetryStale
            else:
                candidates = (
                    await queries.episode_retry_candidates(conn, [parsed])
                ).get(parsed, [])
                if len(candidates) != 1:
                    return _render_retry_choices(request, row, candidates)
                targets = [candidates[0].target]
            count = await queries.retry_failed_episodes(conn, parsed, targets)
        except queries.EpisodeRetryStale:
            candidates = (
                (await queries.episode_retry_candidates(conn, [parsed])).get(parsed, [])
                if is_series
                else []
            )
            available = {item.target for item in candidates}
            selected = {target.choice for target in targets if target in available}
            unavailable = await queries.retry_episode_numbers(
                conn,
                parsed,
                [target.episode_id for target in targets if target not in available],
            )
            return _render_retry_choices(
                request,
                row,
                candidates,
                selected=selected,
                unavailable=unavailable,
                status_code=409,
            )
    if request.headers.get("x-mytube-retry") == "fragment":
        message = translator(resolve_lang(request))("retry_episodes.queued").format(
            count=count
        )
        return JSONResponse({"queued": count, "message": message})
    return RedirectResponse(
        f"/library?retry_title={parsed}&queued={count}", status_code=302
    )


@router.post("/library/{title_id}/delete")
async def delete_route(title_id: str, request: Request):
    """Start the grace window: `GET /v/{slug}` answers 410 immediately.
    Only an 'active' title can be marked for deletion -- the same guard
    rename uses, for the same reason: a title that is not active has no
    live address to protect a mouse slip against.
    """
    try:
        parsed = uuid.UUID(title_id)
    except ValueError:
        return Response(status_code=404)

    settings = get_settings()
    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        row = await queries.library_row(conn, parsed)
        if row is None or row["title_status"] != "active":
            return Response(status_code=404)
        await queries.mark_for_delete(conn, parsed, settings.delete_grace_seconds)

    return RedirectResponse("/library", status_code=302)


@router.post("/library/{title_id}/undo")
async def undo_route(title_id: str, request: Request):
    """Cancel the grace window: only a title currently pending deletion
    may be undone -- a stale page cannot revive a title that was already
    purged or was never marked for deletion in the first place.
    """
    try:
        parsed = uuid.UUID(title_id)
    except ValueError:
        return Response(status_code=404)

    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        row = await queries.library_row(conn, parsed)
        if row is None:
            return Response(status_code=404)
        if row["title_status"] != "pending_delete":
            return Response(status_code=400)
        await queries.cancel_delete(conn, parsed)

    return RedirectResponse("/library", status_code=302)


@router.post("/library/{title_id}/purge")
async def purge_route(title_id: str, request: Request):
    """Skip the wait: reuses `mark_for_delete` with a zero-second
    window rather than a second deletion path (so it can never drift from
    the one the reaper already runs), then awaits one `reap_once` cycle
    inline so the object is actually gone -- and the title actually
    'deleted' -- before this response returns, rather than sometime within
    the next 30-second poll. Only a title already pending deletion may be
    purged: purge is reached from the countdown UI, which only
    ever shows for a title already in that state.
    """
    try:
        parsed = uuid.UUID(title_id)
    except ValueError:
        return Response(status_code=404)

    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        row = await queries.library_row(conn, parsed)
        if row is None:
            return Response(status_code=404)
        if row["title_status"] != "pending_delete":
            return Response(status_code=400)
        await queries.mark_for_delete(conn, parsed, 0)

    await reap_once(pool)

    return RedirectResponse("/library", status_code=302)


@router.get("/check/{slug}")
async def check_page_route(slug: str, request: Request):
    """A `<video>` pointed at the public address for this exact slug,
    never a direct storage URL -- the point is to prove the whole
    delivery chain (resolve, sign, redirect, range-serve), not that an
    object exists somewhere. A slug that does not resolve at all is a
    404; a slug that resolves to a non-active title renders the same
    page with the video element omitted, since the address is real but
    does not currently play.
    """
    settings = get_settings()
    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        resolved = await queries.resolve_slug(conn, slug)
        if resolved is None:
            return Response(status_code=404)
        row = await queries.library_row(conn, resolved["title_id"])

    title_name = row["title_name"] if row is not None else slug
    address = f"{settings.public_base_url}/v/{slug}"

    # The stereo-mode sentence: read
    # straight off the stored edition, never re-derived here -- the
    # layout was decided once, when the file was added or converted, and
    # a page that re-derived it from the file itself could disagree with
    # the badge the library row already shows for the same edition.
    stereo_layout = row.get("stereo_layout") if row is not None else None
    layout_hint_key = None
    if stereo_layout and stereo_layout.startswith("sbs"):
        layout_hint_key = "check.layout_hint.sbs"
    elif stereo_layout and stereo_layout.startswith("ou"):
        layout_hint_key = "check.layout_hint.ou"

    return render(
        request,
        "check.html",
        audio_edition=row,
        title_name=title_name,
        address=address,
        is_active=resolved["status"] == "active",
        layout_hint_key=layout_hint_key,
    )
