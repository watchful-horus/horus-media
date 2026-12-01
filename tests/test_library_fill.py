"""Filling in the library of plays recorded without one (`library_fill`, the Fill in
libraries button under Settings > Servers)."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from horus_media.crypto import TokenCipher
from horus_media.db import connect, migrate
from horus_media.library_fill import LibraryFillError, fill_libraries
from horus_media.main import create_app
from horus_media.store import ServerStore

from .conftest import TOKEN

T0 = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)

PLEX_SECTIONS = {"MediaContainer": {"Directory": [
    {"key": "1", "type": "movie", "title": "Movies"},
    {"key": "2", "type": "show", "title": "TV Shows"},
    {"key": "3", "type": "movie", "title": "Kids Movies"},
    {"key": "4", "type": "artist", "title": "Music"},
]}}
PLEX_TITLES = {
    "1": ["A Film", "Twice Filed", "Some Show"],  # a film that shares a show's name
    "2": ["Some Show", "Dash - Show"],
    "3": ["Twice Filed", "Small Film"],
}


def plex_handler(request: httpx.Request) -> httpx.Response:
    assert request.method == "GET"
    path = request.url.path
    if path == "/library/sections":
        return httpx.Response(200, json=PLEX_SECTIONS)
    if path.startswith("/library/sections/") and path.endswith("/all"):
        key = path.split("/")[3]
        assert request.url.params["type"] == ("2" if key == "2" else "1")
        start = int(request.url.params["X-Plex-Container-Start"])
        size = int(request.url.params["X-Plex-Container-Size"])
        names = PLEX_TITLES[key]
        return httpx.Response(200, json={"MediaContainer": {
            "totalSize": len(names),
            "Metadata": [{"title": n} for n in names[start:start + size]]}})
    return httpx.Response(404)


EMBY_VIEWS = {"Items": [
    {"Id": "v1", "Type": "CollectionFolder", "CollectionType": "movies", "Name": "Movies"},
    {"Id": "v2", "Type": "CollectionFolder", "CollectionType": "tvshows", "Name": "TV Shows"},
    {"Id": "v3", "Type": "CollectionFolder", "CollectionType": "boxsets", "Name": "Collections"},
    {"Id": "v4", "Type": "Channel", "Name": "Trailers"},
]}
EMBY_ITEMS = {
    "v1": [{"Type": "Movie", "Name": "A Film"}, {"Type": "BoxSet", "Name": "Some Show"}],
    "v2": [{"Type": "Series", "Name": "Some Show"}],
}


def emby_handler(request: httpx.Request) -> httpx.Response:
    assert request.method == "GET"
    path, params = request.url.path, request.url.params
    if path == "/Users":
        return httpx.Response(200, json=[
            {"Id": "u1", "Policy": {"IsAdministrator": False}},
            {"Id": "u2", "Policy": {"IsAdministrator": True}}])
    if path == "/Users/u2/Views":
        return httpx.Response(200, json=EMBY_VIEWS)
    if path == "/Items":
        assert params["UserId"] == "u2" and params["Recursive"] == "true"
        assert params["ParentId"] in EMBY_ITEMS, "only film and show libraries are listed"
        items = EMBY_ITEMS[params["ParentId"]]
        return httpx.Response(200, json={"TotalRecordCount": len(items), "Items": items})
    return httpx.Response(404)


@pytest.fixture
def env(tmp_path):
    conn = connect(tmp_path / "h.db")
    migrate(conn)
    return conn, ServerStore(conn, TokenCipher(tmp_path / "h.key"))


def play(conn, server_id, title, kind="movie", library=""):
    n = conn.execute("SELECT COUNT(*) FROM history").fetchone()[0]
    at = (T0 + timedelta(minutes=n)).isoformat()
    conn.execute(
        "INSERT INTO history (server_id, session_key, user, title, media_type, device, platform, "
        "play_method, started_at, last_seen_at, ended_at, library) "
        "VALUES (?, ?, 'alice', ?, ?, 'TV', 'Roku', 'direct_play', ?, ?, ?, ?)",
        (server_id, f"k{n}", title, kind, at, at, at, library))
    conn.commit()


def libraries(conn):
    return dict(conn.execute("SELECT title, library FROM history"))


def test_plex_plays_get_the_library_their_title_is_in(env):
    conn, store = env
    sid = store.add("plex", "Plex", "http://plex", TOKEN)["id"]
    play(conn, sid, "A Film")
    play(conn, sid, "a  FILM")  # spacing and capitals do not matter
    play(conn, sid, "Some Show - Pilot", kind="episode")
    play(conn, sid, "Dash - Show - Part 1 - Again", kind="episode")  # " - " in the show's name
    play(conn, sid, "Some Show")  # the film of that name, not the show
    play(conn, sid, "Twice Filed")  # in two libraries: left alone
    play(conn, sid, "Gone Film")  # no longer on the server
    play(conn, sid, "A Song", kind="track")
    play(conn, sid, "Small Film", library="Already Set")
    result = fill_libraries(store, sid, httpx.MockTransport(plex_handler))
    assert result == {
        "checked": 8, "filled": 5, "several": 1, "not_found": 1, "other": 1, "titles_read": 7,
        "libraries": [{"name": "Movies", "count": 3}, {"name": "TV Shows", "count": 2}]}
    assert libraries(conn) == {
        "A Film": "Movies", "a  FILM": "Movies", "Some Show - Pilot": "TV Shows",
        "Dash - Show - Part 1 - Again": "TV Shows", "Some Show": "Movies", "Twice Filed": "",
        "Gone Film": "", "A Song": "", "Small Film": "Already Set"}
    again = fill_libraries(store, sid, httpx.MockTransport(plex_handler))
    assert again["checked"] == 3 and again["filled"] == 0


def test_plex_titles_are_read_a_page_at_a_time(env, monkeypatch):
    from horus_media.clients import plex
    monkeypatch.setattr(plex, "HISTORY_PAGE", 2)
    conn, store = env
    sid = store.add("plex", "Plex", "http://plex", TOKEN)["id"]
    play(conn, sid, "Some Show")  # the third title of the first library: on its second page
    assert fill_libraries(store, sid, httpx.MockTransport(plex_handler))["filled"] == 1


@pytest.mark.parametrize("kind", ["emby", "jellyfin"])
def test_emby_and_jellyfin_plays_get_their_library(env, kind):
    conn, store = env
    sid = store.add(kind, "Box", "http://box", TOKEN)["id"]
    play(conn, sid, "A Film")
    play(conn, sid, "Some Show - s01e01 - Pilot", kind="episode")
    play(conn, sid, "Some Show")  # only a box set has this name among the films: not found
    result = fill_libraries(store, sid, httpx.MockTransport(emby_handler))
    assert (result["filled"], result["not_found"], result["titles_read"]) == (2, 1, 2)
    assert libraries(conn) == {"A Film": "Movies", "Some Show - s01e01 - Pilot": "TV Shows",
                               "Some Show": ""}


def test_only_that_servers_plays_are_touched(env):
    conn, store = env
    plex = store.add("plex", "Plex", "http://plex", TOKEN)["id"]
    other = store.add("emby", "Emby", "http://emby", TOKEN)["id"]
    play(conn, plex, "A Film")
    play(conn, other, "A Film")
    fill_libraries(store, plex, httpx.MockTransport(plex_handler))
    assert [r[0] for r in conn.execute("SELECT library FROM history ORDER BY server_id")] == [
        "Movies", ""]


def test_a_dry_run_counts_and_writes_nothing(env):
    conn, store = env
    sid = store.add("plex", "Plex", "http://plex", TOKEN)["id"]
    play(conn, sid, "A Film")
    assert fill_libraries(store, sid, httpx.MockTransport(plex_handler), dry_run=True)["filled"] == 1
    assert libraries(conn) == {"A Film": ""}


def test_a_server_that_cannot_be_read_changes_nothing(env):
    conn, store = env
    sid = store.add("plex", "Plex", "http://plex", TOKEN)["id"]
    play(conn, sid, "A Film")
    with pytest.raises(LibraryFillError, match="Could not read the libraries"):
        fill_libraries(store, sid, httpx.MockTransport(lambda r: httpx.Response(500)))
    with pytest.raises(KeyError):
        fill_libraries(store, 99, httpx.MockTransport(plex_handler))
    assert libraries(conn) == {"A Film": ""}


def test_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("HORUS_DB_PATH", str(tmp_path / "horus.db"))
    c = TestClient(create_app(transport=httpx.MockTransport(plex_handler)))
    sid = c.post("/api/servers", json={"type": "plex", "name": "Plex", "url": "http://s",
                                       "token": TOKEN}).json()["id"]
    body = c.post(f"/api/servers/{sid}/fill-libraries").json()
    assert body["checked"] == 0 and body["filled"] == 0 and body["titles_read"] == 7
    assert c.post("/api/servers/99/fill-libraries").status_code == 404


def test_endpoint_says_so_when_the_server_cannot_be_read(tmp_path, monkeypatch):
    monkeypatch.setenv("HORUS_DB_PATH", str(tmp_path / "horus.db"))
    c = TestClient(create_app(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={
        "MediaContainer": {}}) if r.url.path == "/identity" else httpx.Response(503))))
    sid = c.post("/api/servers", json={"type": "plex", "name": "Plex", "url": "http://s",
                                       "token": TOKEN}).json()["id"]
    r = c.post(f"/api/servers/{sid}/fill-libraries")
    assert r.status_code == 422 and "Could not read the libraries" in r.json()["detail"]


def test_a_normal_user_may_not_fill_libraries():
    from horus_media import auth
    assert not auth.role_allows("user", "POST", "/api/servers/1/fill-libraries")
    assert auth.role_allows("admin", "POST", "/api/servers/1/fill-libraries")
