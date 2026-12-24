"""Share browsing: GET /, GET /add/{path:path}, GET /lang/{code}.

Every request path that turns into a filesystem call goes through
`safe_join` first -- a rejected path renders the "cannot reach the share"
state, never a raw exception page. Breadcrumb and row links are always
built here, from the server-validated relative path, never by echoing the
raw request path back into a link.

The file branch of `share_listing_route` is where `ffprobe` runs: once,
when the add form opens, and never while drawing a listing. The
directory branch never imports or calls anything from
`mytube_media.compat` for exactly that reason.

**Nothing synchronous is called bare from this module either** -- the rule
`orchestrator.media.queue`'s docstring states, for the same reason and on
the same event loop. `ffprobe` is a subprocess with a 30-second timeout,
the atom scan walks headers over a network mount with no timeout at all,
and a directory scan is one round trip per entry: run bare, one slow file
on the share freezes video resolution and `/healthz` for every viewer
while the add form draws. Every filesystem and subprocess call here goes
through `asyncio.to_thread`.
"""

import asyncio
import shutil
import uuid
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response

from mytube_media.compat import (
    AUDIO_MODES,
    DURATION_MISMATCH_THRESHOLD_SECONDS,
    AudioTrack,
    ProbeError,
    analyze,
    can_upload_audio_copy,
    copy_refusal,
    default_audio_mode,
    duration_gap_seconds,
    external_audio_track,
    moov_before_mdat,
    probe,
)
from mytube_media.share import (
    ShareEscape,
    ShareUnavailable,
    list_dir,
    relative_to_root,
    safe_join,
)
from mytube_media.subtitles import (
    AUDIO_SIDECAR_EXTENSIONS,
    SUBTITLE_EXTENSIONS,
    external_audio_tracks,
    external_tracks,
    walk_sidecars,
)
from orchestrator import auth
from orchestrator.config import get_settings
from orchestrator.db import queries
from orchestrator.language import language_from_tokens, resolve_track_kind
from orchestrator.media.add import (
    SlugPlan,
    plan_slug,
    required_free_bytes,
    suggest_edition_slug,
)
from orchestrator.recognize import recognize_filename, same_episode
from orchestrator.slugs import SlugError, normalize_slug
from orchestrator.web.templates import LOCALES, render

router = APIRouter()

# The files the "Browse files" picker lists for each kind; any other kind
# is refused rather than defaulting to one of the two.
_PICKER_EXTENSIONS = {
    "subtitle": SUBTITLE_EXTENSIONS,
    "audio": AUDIO_SIDECAR_EXTENSIONS,
}

# What the folder button's own gate (and the folder confirmation screen
# behind it) treats as a video file at all. This project's own library is
# entirely MKV/MP4 remuxes and the odd untouched rip; the rest of this list
# is the same standalone-container family a release could plausibly arrive
# in, kept narrow rather than every extension a media player recognises --
# a stray .txt or .nfo sitting beside the episodes must never be offered a
# checkbox on the folder screen.
VIDEO_EXTENSIONS = frozenset(
    {"mp4", "mkv", "avi", "webm", "mov", "wmv", "m4v", "ts", "m2ts"}
)

# Below this count the folder button does not render at all -- a single
# video file already has its own one-at-a-time add form, and a folder
# holding one has nothing for the confirmation screen to group.
MIN_VIDEO_FILES_FOR_FOLDER_ADD = 2


def _is_video_file(name: str) -> bool:
    return Path(name).suffix.lstrip(".").lower() in VIDEO_EXTENSIONS


def _folder_href(rel_path: str) -> str:
    """`/add-folder/{rel_path}`, the same per-segment percent-encoding
    `_href` already applies for `/add/{rel_path}` -- a second, one-line
    function rather than a shared helper taking a prefix, since the two
    routes' own path prefixes are the only thing that would ever differ
    between them.
    """
    if not rel_path:
        return "/add-folder"
    return "/add-folder/" + "/".join(
        quote(part, safe="") for part in rel_path.split("/")
    )


def _folder_button_context(
    rel_path: str, entries, already_added_by_path: dict
) -> dict | None:
    """`None` when the folder button does not render at all: fewer than
    `MIN_VIDEO_FILES_FOR_FOLDER_ADD` video files
    directly in this listing. Otherwise the button's own label key, href
    and file count -- computed once, here, from data
    `share_listing_route` already has (its own entries and the
    already-added lookup it already ran for this exact folder), so the
    gate costs no extra filesystem or database read and nothing is probed
    before the click.

    The label switches to the edition-folder variant only when
    *every* video file in this listing already resolves to an episode of
    one and the same title -- decided here, once, as the `is_edition`
    flag, so the gate is decided in one place.

    **The href never carries the mode.** It used to have the edition mode
    appended to it as a query string, but the button is the submit of a
    `<form method="get">`, and a GET form discards whatever
    query its own action carries and rebuilds one from its own fields on
    submit -- so a query appended here never survived a click. `is_edition`
    is returned instead, and `share_listing.html` renders it as a hidden
    field inside the form, the one place a GET form can actually carry it.
    """
    video_entries = [e for e in entries if not e.is_dir and _is_video_file(e.name)]
    if len(video_entries) < MIN_VIDEO_FILES_FOR_FOLDER_ADD:
        return None

    title_ids = set()
    for entry in video_entries:
        row = already_added_by_path.get(entry.rel_path)
        if row is None:
            title_ids = None
            break
        title_ids.add(row["title_id"])

    is_edition = bool(title_ids) and len(title_ids) == 1
    return {
        "href": _folder_href(rel_path),
        "is_edition": is_edition,
        "count": len(video_entries),
    }


def _folder_segments_relative_to(source: Path, candidate: Path) -> tuple[str, ...]:
    """The folder names between `source`'s own directory and `candidate`
    -- the same relative shape `mytube_media.subtitles.walk_sidecars`
    already computes for its own `SidecarCandidate.folder_segments`,
    re-derived here for a `SubtitleTrack` (`external_tracks`'s own return
    shape), which does not carry that field itself. Not a second
    directory scan -- this is a pure path computation over two paths the
    caller already resolved.
    """
    try:
        rel = candidate.relative_to(source.parent.resolve())
    except ValueError:
        return ()
    return rel.parent.parts


def _resolve_sidecar_language(*tokens: str | None) -> str | None:
    """The language chain -- a tag, then a filename suffix, then folder
    tokens, in that order -- as one call: `None` entries (a tag or suffix
    the candidate simply does not carry) are dropped before the resolver
    ever sees them, since `resolve_language` has no real token to check a
    missing one against.
    """
    tag, _source_token = language_from_tokens([token for token in tokens if token])
    return tag


def _resolve_track_kind_from_folders(folder_segments) -> str | None:
    """Signs-only versus full, read from the folder tokens between
    the source and the sidecar. The first token that resolves to either
    word wins; a folder that names neither is neither invented.
    """
    for token in folder_segments:
        kind = resolve_track_kind(token)
        if kind in ("signs_only", "full"):
            return kind
    return None


def _href(rel_path: str) -> str:
    """`/add/{rel_path}`, each segment percent-encoded so a folder or file
    name with a space or a reserved character still produces a working
    link -- the "/" separators between segments are never encoded, since
    those are ours, not part of any one name.
    """
    if not rel_path:
        return "/add"
    return "/add/" + "/".join(quote(part, safe="") for part in rel_path.split("/"))


def _breadcrumb(rel_path: str) -> list[dict]:
    """One entry per path segment plus the root, each carrying the label to
    display and the href to navigate to -- built from the validated path
    the server already resolved, never from the raw request path.
    """
    crumbs = [{"label": None, "href": "/add", "is_root": True}]
    if not rel_path:
        return crumbs
    parts = rel_path.split("/")
    accumulated: list[str] = []
    for part in parts:
        accumulated.append(part)
        crumbs.append(
            {"label": part, "href": _href("/".join(accumulated)), "is_root": False}
        )
    return crumbs


async def _resolve_share_path(root: Path, rel: str) -> tuple[Path, str, bool]:
    """Validate `rel` against the mount root and answer the three facts
    every share route needs from it -- the resolved target, its canonical
    share-relative path, and whether it is a file -- in one thread hop
    rather than three separate stat round trips on the event loop.

    Raises `ShareEscape` exactly as `safe_join` does; the caller renders
    the "cannot reach the share" state from it.
    """

    def _work() -> tuple[Path, str, bool]:
        target = safe_join(root, rel)
        return target, relative_to_root(root, target), target.is_file()

    return await asyncio.to_thread(_work)


def _unreachable_response(request: Request, status_code: int):
    return render(
        request,
        "share_listing.html",
        status_code=status_code,
        share_unreachable=True,
        entries=[],
        breadcrumb=_breadcrumb(""),
    )


async def _render_add_form(
    request: Request,
    target: Path,
    rel_path: str,
    *,
    submitted=None,
    selected_audio: AudioTrack | None = None,
    audio_mode_error: str | None = None,
    status_code: int = 200,
):
    """The verdict, the tracks, the address, and whether this exact source
    has been added before. `ffprobe` runs once, right here, for this one
    file.
    """
    submitted = submitted or {}
    settings = get_settings()
    entry_name = target.name
    # Recognised once, up front -- the name field, the episode
    # number field and the title-match lookup below all read this same
    # result, never a second parse of the same filename.
    recognised = recognize_filename(entry_name)

    try:
        probe_json = await asyncio.to_thread(probe, target)
    except ProbeError:
        probe_json = None

    verdict = None
    if probe_json is not None:
        try:
            moov_first = await asyncio.to_thread(moov_before_mdat, target)
        except OSError:
            # The probe above already proved the file is readable media;
            # a byte-level read failing here would be a race with the
            # share (file removed/moved mid-request) rather than a real
            # verdict -- treat it the same as "not faststart", the safe
            # default that never claims already_correct incorrectly.
            moov_first = False
        verdict = analyze(probe_json, moov_first=moov_first, filename=entry_name)

    # External subtitle sidecars -- a filesystem-only search, no probe
    # needed, but scoped to a readable/probed source anyway (an unprobed
    # file shows no track picker of any kind, embedded or external). Runs
    # off the event loop like every other filesystem walk this route
    # makes.
    root = Path(settings.share_root)
    subtitle_tracks_external: list[dict] = []
    audio_tracks_external: list[dict] = []
    if verdict is not None:
        try:
            found = await asyncio.to_thread(external_tracks, target, root)
        except (OSError, TypeError):
            # Best-effort: a sidecar scan going wrong (an unreadable
            # directory, or -- in one existing test's own deliberate
            # dangerous-path double -- a stand-in object that is not a
            # real Path) never breaks the rest of the form.
            found = []
        for track in found:
            candidate_path = Path(track.path)
            try:
                rel = relative_to_root(root, candidate_path)
            except ValueError:
                continue
            folder_segments = _folder_segments_relative_to(target, candidate_path)
            subtitle_tracks_external.append(
                {
                    "rel_path": rel,
                    "name": candidate_path.name,
                    "folder_label": "/".join(folder_segments),
                    # The tag inside the file first -- a bare
                    # sidecar text file carries none, so only the suffix
                    # (`track.language`, `_match_sidecar`'s own raw
                    # return) and the folder tokens are real candidates
                    # here.
                    "language": _resolve_sidecar_language(
                        track.language, *folder_segments
                    ),
                    "track_kind": _resolve_track_kind_from_folders(folder_segments),
                }
            )

        # External audio dubs: matched by the episode number this single
        # file's own name recognises, the same number match the
        # folder-wide flow reuses. A file
        # nothing recognises an episode number from has no number to pair
        # a dub against, so the search is simply not run for it rather
        # than guessed -- an empty audio_tracks_external list, not an
        # error.
        if recognised.episode is not None:
            try:
                audio_candidates = await asyncio.to_thread(
                    external_audio_tracks,
                    target,
                    root,
                    same_episode(recognised.episode),
                )
            except (OSError, TypeError):
                audio_candidates = []
            for candidate in audio_candidates:
                try:
                    audio_rel = relative_to_root(root, candidate.path)
                except ValueError:
                    continue
                folder_label = "/".join(candidate.folder_segments)
                try:
                    probed = await asyncio.to_thread(
                        external_audio_track, candidate.path, folder_label=folder_label
                    )
                except ProbeError:
                    # A dub the walker found but ffprobe cannot read is
                    # skipped, never shown as a choice with nothing behind
                    # it -- the same degrade-to-absent rule the sidecar
                    # walk itself already applies to a filesystem error.
                    continue
                gap = duration_gap_seconds(
                    verdict.duration_seconds, probed.duration_seconds
                )
                audio_tracks_external.append(
                    {
                        "rel_path": audio_rel,
                        "name": Path(candidate.path).name,
                        "folder_label": folder_label,
                        "language": _resolve_sidecar_language(
                            probed.language,
                            candidate.suffix,
                            *candidate.folder_segments,
                        ),
                        "codec": probed.codec,
                        "copy_refusal": copy_refusal(probed),
                        "default_audio_mode": default_audio_mode(probed),
                        "duration_warning": (
                            gap is not None
                            and gap > DURATION_MISMATCH_THRESHOLD_SECONDS
                        ),
                        "duration_gap_seconds": gap,
                    }
                )

    pool = request.app.state.db_pool
    convert_estimate_value = None
    title_match = None
    title_match_episode = None
    edition_target = None
    edition_slug_suggestion = ""
    async with pool.acquire() as conn:
        try:
            slug_plan: SlugPlan = await plan_slug(conn, recognised.name)
        except SlugError:
            # A filename that transliterates to nothing usable (pure
            # emoji/punctuation) is a real, if rare, edge on a share this
            # code does not control the naming of -- render the same
            # "cannot reach" state a rejected path already uses rather
            # than a raw 500, and let the operator rename the file on the
            # share and try again.
            return _unreachable_response(request, status_code=400)

        already_added_rows = await queries.editions_by_source_paths(conn, [rel_path])
        already_added = already_added_rows[0] if already_added_rows else None

        # A title-level match can only ever apply to a path that
        # was never added before -- once the exact source is already an
        # edition of something, that IS the match, and it is always the
        # stronger (exact-source) one of the two (the four banner states
        # are mutually exclusive by construction, not by a later check).
        # With no parsed episode number there is nothing to attach this
        # file at, so the lookup does not even run.
        if already_added is None and recognised.episode is not None:
            try:
                candidate_title_slug = normalize_slug(recognised.name)
            except SlugError:
                candidate_title_slug = None
            if candidate_title_slug:
                title_match = await queries.title_by_current_slug(
                    conn, candidate_title_slug
                )
            if title_match is not None:
                title_match_episode = await queries.episode_by_number(
                    conn, title_match["title_id"], recognised.episode
                )

        # The "add an edition" entry point (a click on this same page's
        # own confirm-gate CTA, or a deep link from the library's own
        # "Add edition" action) -- a GET query param, resolved fresh
        # against the database every time, never trusted as a bare string
        # past this point.
        mode = "new"
        target_episode_id = None
        raw_target_episode = submitted.get(
            "target_episode_id", request.query_params.get("target_episode_id")
        )
        if raw_target_episode:
            try:
                parsed_episode_id = uuid.UUID(raw_target_episode)
            except ValueError:
                parsed_episode_id = None
            if parsed_episode_id is not None:
                edition_target = await queries.episode_with_title(
                    conn, parsed_episode_id
                )
                if edition_target is not None:
                    target_episode_id = parsed_episode_id
                    mode = "edition"

        target_title_id = None
        if mode != "edition":
            raw_target_title = submitted.get(
                "target_title_id", request.query_params.get("target_title_id")
            )
            if (
                raw_target_title
                and title_match is not None
                and title_match_episode is None
                and raw_target_title == str(title_match["title_id"])
            ):
                target_title_id = title_match["title_id"]
                mode = "attach"

        if mode == "edition" and verdict is not None:
            existing_technical = await queries.default_edition_technical(
                conn, target_episode_id
            )
            taken_languages = await queries.audio_languages_on_episode(
                conn, target_episode_id
            )
            default_track = next(
                (t for t in verdict.tracks if t.index == verdict.default_track_index),
                None,
            )
            candidate_technical = {
                "audio_language": default_track.language if default_track else None,
                "audio_studio_folder": None,
                "width": verdict.width,
                "height": verdict.height,
                "subtitle_language": None,
                "subtitle_signs_only": None,
                "is_transcode": False,
                "video_codec": None,
            }
            edition_slug_suggestion = suggest_edition_slug(
                existing=dict(existing_technical) if existing_technical else {},
                candidate=candidate_technical,
                taken_audio_languages=frozenset(taken_languages),
            )

        if verdict is not None and verdict.duration_seconds:
            # Local import: routes_titles.py already imports this module
            # for _resolve_share_path/_unreachable_response, so importing
            # it back at module scope here would be circular. Deferred
            # until this function actually runs, by which point both
            # modules have finished loading.
            from orchestrator.web.routes_titles import convert_estimate_seconds

            convert_estimate_value = await convert_estimate_seconds(
                conn, verdict.duration_seconds, settings
            )

    reuse_confirmed = (
        submitted.get("confirm_reuse") == "true"
        or request.query_params.get("confirm_reuse") == "1"
    )

    try:
        size_bytes = await asyncio.to_thread(lambda: target.stat().st_size)
    except OSError:
        size_bytes = 0
    if verdict is not None and verdict.size_bytes:
        size_bytes = verdict.size_bytes

    if selected_audio is None and verdict is not None:
        selected_audio = next(
            (
                track
                for track in verdict.tracks
                if track.index == verdict.default_track_index
            ),
            None,
        )
    submitted_mode = submitted.get("audio_mode")
    selected_mode = (
        submitted_mode
        if submitted_mode in AUDIO_MODES
        else default_audio_mode(selected_audio)
        if selected_audio
        else "aac"
    )
    selected_copy_reason = copy_refusal(selected_audio)
    already_correct = (
        selected_mode == "copy"
        and selected_copy_reason is None
        and selected_audio is not None
        and selected_audio.external_path is None
        and probe_json is not None
        and can_upload_audio_copy(
            probe_json, selected_audio.index, moov_first=moov_first
        )
    )
    add_required_bytes = add_free_bytes = 0
    if verdict is not None and verdict.eligible:
        add_required_bytes = required_free_bytes(
            size_bytes, already_correct=already_correct
        )
        add_free_bytes = await asyncio.to_thread(
            lambda: shutil.disk_usage(settings.work_dir).free
        )
    not_enough_space = add_free_bytes < add_required_bytes

    estimate_seconds = 0.0
    if settings.add_estimate_mb_per_second > 0:
        estimate_seconds = size_bytes / (
            settings.add_estimate_mb_per_second * 1024 * 1024
        )

    # A title-level match cannot occur any more -- every already-added
    # source or already-taken episode number is offered as an edition
    # instead, gating the two primary actions until the operator either
    # accepts that offer (mode == "edition") or picks a different file.
    # The tombstone gate only applies while a brand new title's own slug
    # is actually being claimed (mode == "new").
    gate_pending = (
        already_added is not None or title_match_episode is not None
    ) and mode != "edition"
    tombstone_blocks = mode == "new" and slug_plan.is_tombstone and not reuse_confirmed

    can_add = bool(
        verdict is not None
        and verdict.eligible
        and not tombstone_blocks
        and not not_enough_space
        and not gate_pending
    )

    can_convert = bool(
        verdict is not None
        and verdict.tracks
        # A conversion needs an audio track chosen exactly as a copy does
        # -- a source with none has no add path either way (see
        # analyze()'s own reason.no_audio branch).
        and not tombstone_blocks
        and not gate_pending
    )

    # Computed here, not concatenated in the template: the template-key
    # scan test_i18n.py::test_every_template_translation_key_exists_in_both_catalogs
    # runs looks for a literal t("...") string and would otherwise flag
    # the shared prefix "layout.detected." itself as if it were a key.
    layout_detected_key = (
        "layout.detected." + verdict.stereo_layout_source
        if verdict is not None
        else None
    )

    edition_offer_episode_id = None
    if already_added is not None:
        edition_offer_episode_id = dict(already_added).get("episode_id")
    elif title_match_episode is not None:
        edition_offer_episode_id = title_match_episode["episode_id"]

    return render(
        request,
        "add_form.html",
        status_code=status_code,
        submitted=submitted,
        selected_audio=selected_audio,
        selected_audio_mode=selected_mode,
        selected_audio_choice=submitted.get("audio_choice")
        or (f"embedded:{verdict.default_track_index}" if verdict else ""),
        selected_subtitle_choice=submitted.get("subtitle_choice", "none"),
        selected_copy_reason=selected_copy_reason,
        audio_mode_error=audio_mode_error,
        copy_refusal=copy_refusal,
        default_audio_mode=default_audio_mode,
        entry_name=entry_name,
        recognised=recognised,
        rel_path=rel_path,
        verdict=verdict,
        layout_detected_key=layout_detected_key,
        probe_failed=probe_json is None,
        slug_plan=slug_plan,
        already_added=already_added,
        title_match=title_match,
        title_match_episode=title_match_episode,
        mode=mode,
        target_title_id=target_title_id,
        target_episode_id=target_episode_id,
        edition_target=edition_target,
        edition_slug_suggestion=edition_slug_suggestion,
        reuse_confirmed=reuse_confirmed,
        size_bytes=size_bytes,
        estimate_seconds=estimate_seconds,
        add_required_bytes=add_required_bytes,
        add_free_bytes=add_free_bytes,
        not_enough_space=not_enough_space,
        convert_estimate_seconds=convert_estimate_value,
        subtitle_tracks_external=subtitle_tracks_external,
        audio_tracks_external=audio_tracks_external,
        can_add=can_add,
        can_convert=can_convert,
        reuse_href=_href(rel_path) + "?confirm_reuse=1",
        edition_offer_href=(
            _href(rel_path) + f"?target_episode_id={edition_offer_episode_id}"
            if edition_offer_episode_id is not None
            else None
        ),
        attach_offer_href=(
            _href(rel_path) + f"?target_title_id={title_match['title_id']}"
            if title_match is not None and title_match_episode is None
            else None
        ),
        form_action=_href(rel_path),
    )


@router.get("/")
async def share_root_route():
    return RedirectResponse("/add", status_code=302)


@router.get("/add")
@router.get("/add/{path:path}")
async def share_listing_route(request: Request, path: str = ""):
    settings = get_settings()
    root = Path(settings.share_root)

    # `rel_path` is canonical from here on, never the raw request segment:
    # an edition's source_path is an identity, and `Movies/../a.mkv`
    # naming the same file as `a.mkv` under a second string is what makes
    # the "already added" chip stop matching (and puts `..` in a
    # breadcrumb).
    try:
        target, rel_path, is_file = await _resolve_share_path(root, path)
    except ShareEscape:
        return _unreachable_response(request, status_code=400)

    if is_file:
        return await _render_add_form(request, target, rel_path)

    try:
        entries = await asyncio.to_thread(list_dir, target, root)
    except ShareUnavailable:
        return _unreachable_response(request, status_code=503)

    # One query for the whole folder (never one per row): which of
    # these files already have an edition, keyed by source path.
    file_paths = [entry.rel_path for entry in entries if not entry.is_dir]
    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        already_added_rows = await queries.editions_by_source_paths(conn, file_paths)
    already_added_by_path = {row["source_path"]: row for row in already_added_rows}

    rows = [
        {
            "name": entry.name,
            "is_dir": entry.is_dir,
            "size": entry.size,
            "href": _href(entry.rel_path),
            "already_added": already_added_by_path.get(entry.rel_path),
        }
        for entry in entries
    ]

    return render(
        request,
        "share_listing.html",
        share_unreachable=False,
        entries=rows,
        breadcrumb=_breadcrumb(rel_path),
        folder_button=_folder_button_context(rel_path, entries, already_added_by_path),
    )


@router.get("/sidecar-picker/{path:path}")
async def sidecar_picker_route(request: Request, path: str, kind: str = ""):
    """The add form's "Browse files" list: every subtitle or audio file
    under the source's folder, whatever its name, so the operator can pick
    the one automatic pairing missed. The episode's own files come first,
    from a walk of their own, so the walker's result cap cannot push them
    out of a long series.

    Every candidate passed the walker's containment check against the
    share root, so this route never discloses a folder the add form could
    not already open.
    """
    extensions = _PICKER_EXTENSIONS.get(kind)
    if extensions is None:
        return Response(status_code=400)

    settings = get_settings()
    root = Path(settings.share_root)
    try:
        target, rel_path, is_file = await _resolve_share_path(root, path)
    except ShareEscape:
        return Response(status_code=400)
    if not is_file:
        return Response(status_code=400)

    def walk(match):
        return walk_sidecars(
            target, root, extensions=extensions, folder_names=(), match=match
        )

    episode = recognize_filename(target.name).episode
    try:
        own = (
            await asyncio.to_thread(walk, same_episode(episode))
            if episode is not None
            else []
        )
        everything = await asyncio.to_thread(walk, lambda _path: True)
    except (OSError, TypeError):
        own, everything = [], []

    own_paths = {candidate.path for candidate in own}
    candidates = [
        {
            "rel_path": relative_to_root(root, candidate.path),
            "name": candidate.path.name,
            "folder_label": "/".join(candidate.folder_segments),
        }
        for candidate in own + [c for c in everything if c.path not in own_paths]
    ]
    return render(request, "partials/sidecar_picker.html", candidates=candidates)


@router.get("/lang/{code}")
async def set_lang_route(code: str, request: Request):
    # The same off-site-redirect hole used to be guarded by its own
    # three-line check here; auth.safe_next is the one shared function now
    # (see auth.py's own docstring for the slash-backslash case this adds).
    next_url = auth.safe_next(request.query_params.get("next", "/"), fallback="/")

    response = RedirectResponse(next_url, status_code=302)
    if code in LOCALES:
        response.set_cookie("mytube_lang", code)
    return response
