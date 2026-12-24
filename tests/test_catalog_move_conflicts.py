import json
import uuid
from html.parser import HTMLParser
from pathlib import Path

import httpx
import pytest
from conftest import SESSION_COOKIE

from orchestrator.config import get_settings
from orchestrator.db import queries
from orchestrator.main import app
from orchestrator.media.add import (
    nearest_free_episode_number,
    parse_move_episode_number,
)
from orchestrator.slugs import normalize_slug
from orchestrator.web import routes_folder


class Controls(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.inputs = {}
        self.buttons = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "input" and "name" in attrs:
            self.inputs.setdefault(attrs["name"], []).append(attrs)
        elif tag == "button":
            self.buttons.append(attrs)

    def field(self, name):
        return self.inputs[name][0]


@pytest.fixture
async def client_factory(app_pool, signed_in, settings):
    get_settings.cache_clear()

    def client(locale):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            cookies={**SESSION_COOKIE, "mytube_lang": locale},
        )

    yield client
    get_settings.cache_clear()


async def _title(conn, name, slug, *, source=None):
    edition = uuid.uuid4()
    key = f"{edition}.mp4"
    title = await queries.create_title_with_edition(
        conn, name, slug, edition, key, source_path=source
    )
    return title, edition, key


def test_suggestions_obey_boundaries_and_prefer_the_higher_tie():
    maximum = 2**31 - 1
    assert nearest_free_episode_number(3, {3}) == 4
    assert nearest_free_episode_number(3, {2, 3, 4}) == 5
    assert nearest_free_episode_number(0, {0, 1}) == 2
    assert nearest_free_episode_number(maximum, {maximum}) == maximum - 1
    assert parse_move_episode_number(str(maximum)) == maximum
    assert parse_move_episode_number(str(maximum + 1)) is None
    assert parse_move_episode_number("²") is None


@pytest.mark.integration
async def test_standalone_move_preserves_filtered_destination_until_explicit_confirmation(
    raw_conn,
    client_factory,
):
    token = uuid.uuid4().hex[:8]
    target, _, _ = await _title(raw_conn, "Selected destination", f"selected-{token}")
    old_slug = f"old-{token}"
    source, edition, key = await _title(raw_conn, "Standalone source", old_slug)
    path = f"/library/title/{source}/move"
    form = {
        "mode": "existing",
        "target_title_id": str(target),
        "number": "01",
        "name": "Alternate title",
        "filter": "filter that excludes the selection",
    }

    async with client_factory("en") as client:
        response = await client.post(path, data=form)
        assert response.status_code == 200
        assert "Episode 1 is already taken." in response.text
        assert "Select number 2" in response.text
        controls = Controls(response.text)
        assert controls.field("name")["value"] == form["name"]
        assert controls.field("filter")["value"] == form["filter"]
        target_field = controls.field("target_title_id")
        assert target_field["value"] == str(target) and "checked" in target_field
        number = controls.field("number")
        assert number["value"] == "01"
        assert number["aria-invalid"] == "true"
        assert number["aria-describedby"] == "move-number-conflict"
        assert "autofocus" in number
        assert any(
            button.get("data-select-number") == "2" and button["type"] == "button"
            for button in controls.buttons
        )
        assert await queries.taken_episode_numbers(raw_conn, target) == {1}
        assert (await queries.resolve_slug(raw_conn, old_slug))["title_id"] == source

        response = await client.post(path, data={**form, "number": "2"})

    assert response.status_code == 200
    assert await queries.taken_episode_numbers(raw_conn, target) == {1, 2}
    assert (await queries.resolve_slug(raw_conn, old_slug))["title_id"] == target
    assert await queries.edition_object_key(raw_conn, edition) == key


@pytest.mark.integration
async def test_concurrent_folder_conflict_rolls_back_earlier_writes_and_keeps_choices(
    raw_conn,
    client_factory,
    tmp_path,
    monkeypatch,
):
    token = uuid.uuid4().hex[:8]
    series = "Catalog Movement x" + token.translate(
        str.maketrans("0123456789", "abcdefghij")
    )
    folder = tmp_path / series
    folder.mkdir()
    paths = [folder / f"{series} - {index:02}.mkv" for index in range(1, 4)]
    for path in paths:
        path.write_bytes(b"fixture")
    sources = [str(path.relative_to(tmp_path)) for path in paths]
    monkeypatch.setenv("MYTUBE_SHARE_ROOT", str(tmp_path))
    monkeypatch.setenv("MYTUBE_WORK_DIR", str(tmp_path))
    probe = json.loads(
        (Path(__file__).parent / "fixtures/probe/compatible.json").read_text()
    )
    monkeypatch.setattr(routes_folder, "probe", lambda path: probe)

    old_slug = f"folder-source-{token}"
    source, edition, key = await _title(
        raw_conn, "Standalone file", old_slug, source=sources[0]
    )
    target, _, _ = await _title(raw_conn, series, normalize_slug(series))
    read_taken = queries.taken_episode_numbers
    occupied_between_reads = False

    async def occupy_after_preflight_read(conn, title):
        nonlocal occupied_between_reads
        snapshot = await read_taken(conn, title)
        if title == target and conn is not raw_conn and not occupied_between_reads:
            occupied_between_reads = True
            competing_edition = uuid.uuid4()
            await queries.attach_episode_to_title(
                raw_conn, target, 7, competing_edition, f"{competing_edition}.mp4"
            )
        return snapshot

    monkeypatch.setattr(queries, "taken_episode_numbers", occupy_after_preflight_read)
    form = {
        "group": "0",
        "title_mode": "existing",
        "target_title_id": str(target),
        "name": "Edited name",
        "slug": "edited-slug",
        "audio_choice": "embedded:0",
        "subtitle_choice": "none",
        "stereo_layout": "2d",
        "include_0": "1",
        "move_0": "1",
        "include_1": "1",
        "include_2": "1",
        "episode_number_0": "07",
        "episode_number_1": "6",
        "episode_number_2": "8",
        "add": "1",
    }
    async with client_factory("ru") as client:
        response = await client.post(f"/add-folder/{series}", data=form)
        assert response.status_code == 200
        assert occupied_between_reads
        assert "Номер эпизода 7 уже занят." in response.text
        assert "Выбрать номер 9" in response.text
        controls = Controls(response.text)
        number = controls.field("episode_number_0")
        assert number["value"] == "07"
        assert number["aria-describedby"] == "folder-episode-number-0-conflict"
        assert number["aria-invalid"] == "true"
        assert "autofocus" in number
        assert "checked" in controls.field("move_0")
        assert "checked" in controls.field("include_0")
        assert controls.field("episode_number_1")["value"] == "6"
        assert controls.field("episode_number_2")["value"] == "8"
        assert controls.field("name")["value"] == form["name"]
        assert controls.field("slug")["value"] == form["slug"]
        assert await read_taken(raw_conn, target) == {1, 7}
        assert (await queries.resolve_slug(raw_conn, old_slug))["title_id"] == source
        assert (
            await raw_conn.fetchval(
                "SELECT count(*) FROM editions WHERE source_path = ANY($1::text[])",
                sources[1:],
            )
            == 0
        )

        response = await client.post(
            f"/add-folder/{series}", data={**form, "episode_number_0": "9"}
        )

    assert response.status_code == 302
    assert await read_taken(raw_conn, target) == {1, 6, 7, 8, 9}
    assert (await queries.resolve_slug(raw_conn, old_slug))["title_id"] == target
    assert await queries.edition_object_key(raw_conn, edition) == key
