"""The watch statistics on the Activity page (`stats.compute_watch`, `/api/stats/watch`)."""

from datetime import UTC, date, datetime, timedelta

import httpx
import pytest

from horus_media.crypto import TokenCipher
from horus_media.db import connect, migrate
from horus_media.poller import poll_once
from horus_media.stats import compute_watch
from horus_media.store import ServerStore

from .conftest import TOKEN

T0 = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)
DAY = date(2026, 3, 10)


@pytest.fixture
def conn(tmp_path):
    conn = connect(tmp_path / "h.db")
    migrate(conn)
    ServerStore(conn, TokenCipher(tmp_path / "h.key")).add("plex", "Plex", "http://plex", TOKEN)
    return conn


def play(conn, user, title, kind="movie", start=0, minutes=60, method="direct_play",
         library="", imported=0):
    began = T0 + timedelta(minutes=start)
    ended = began + timedelta(minutes=minutes)
    conn.execute(
        "INSERT INTO history (server_id, session_key, user, title, media_type, device, platform, "
        "play_method, started_at, last_seen_at, ended_at, imported, library) "
        "VALUES (1, ?, ?, ?, ?, 'TV', 'Roku', ?, ?, ?, ?, ?, ?)",
        (f"k{conn.execute('SELECT COUNT(*) FROM history').fetchone()[0]}", user, title, kind,
         method, began.isoformat(), ended.isoformat(), ended.isoformat(), imported, library),
    )


def watch(conn, **kwargs):
    return compute_watch(conn, DAY, DAY, UTC, **kwargs)


def test_most_watched_counts_plays_and_most_popular_counts_people(conn):
    for start in (0, 100, 200):
        play(conn, "alice", "Film A", start=start)
    play(conn, "alice", "Film B", start=300)
    play(conn, "Bob", "Film B", start=400)
    play(conn, "bob", "Film B", start=500)  # the same person, written differently
    data = watch(conn)
    assert data["movies"]["watched"] == [  # level on plays: the one more people played is first
        {"name": "Film B", "count": 3}, {"name": "Film A", "count": 3}]
    assert data["movies"]["popular"] == [
        {"name": "Film B", "count": 2}, {"name": "Film A", "count": 1}]
    assert data["shows"] == {"watched": [], "popular": []}
    assert data["total_plays"] == 6


def test_users_are_ranked_by_plays_whatever_the_capitals(conn):
    play(conn, "alice", "Film A")
    play(conn, "Bob", "Film B", start=100)
    play(conn, "bob", "Film C", start=200)
    play(conn, "", "Some Show - Pilot", kind="episode", start=300)  # nobody named
    play(conn, "carol", "A Song", kind="track", start=400)  # every kind of play counts
    users = watch(conn)["users"]
    assert users[0] == {"name": "bob", "count": 2}  # the newest spelling
    assert sorted(u["name"] for u in users[1:]) == ["Unknown", "alice", "carol"]
    assert all(u["count"] == 1 for u in users[1:])


def test_users_stop_at_ten(conn):
    for n in range(12):
        play(conn, f"user{n}", "Film A", start=n * 10)
    assert len(watch(conn)["users"]) == 10


def test_episodes_are_counted_under_their_show(conn):
    play(conn, "alice", "Some Show - Pilot", kind="episode")
    play(conn, "alice", "Some Show - The Second One", kind="episode", start=100)
    play(conn, "bob", "Other Show - Part 1 - Again", kind="Episode", start=200)
    play(conn, "bob", "No Show Name", kind="episode", start=300)
    play(conn, "bob", "A Song", kind="track", start=400)  # neither a film nor an episode
    data = watch(conn)
    assert data["shows"]["watched"] == [
        {"name": "Some Show", "count": 2}, {"name": "No Show Name", "count": 1},
        {"name": "Other Show", "count": 1}]
    assert data["movies"]["watched"] == []


def test_lists_stop_at_ten(conn):
    for i in range(12):
        play(conn, "alice", f"Film {i:02}", start=i * 10, minutes=5)
    data = watch(conn)
    assert len(data["movies"]["watched"]) == 10
    assert len(data["recent"]) == 10


def test_recent_is_newest_first_with_who_and_where(conn):
    play(conn, "alice", "Old Film", start=0)
    play(conn, "bob", "Some Show - Pilot", kind="episode", start=120)
    recent = watch(conn)["recent"]
    assert [(r["title"], r["user"], r["server"]) for r in recent] == [
        ("Some Show - Pilot", "bob", "Plex"), ("Old Film", "alice", "Plex")]
    assert recent[0]["started_at"] == (T0 + timedelta(minutes=120)).isoformat()


def test_libraries_and_the_plays_without_one(conn):
    play(conn, "alice", "Film A", library="Movies")
    play(conn, "alice", "Some Show - Pilot", kind="episode", start=100, library="TV Shows")
    play(conn, "bob", "Some Show - Two", kind="episode", start=200, library="TV Shows")
    play(conn, "bob", "Film B", start=300)
    data = watch(conn)
    assert data["libraries"] == [{"name": "TV Shows", "count": 2}, {"name": "Movies", "count": 1}]
    assert data["without_library"] == 1


def test_most_streams_at_once(conn):
    play(conn, "alice", "Film A", start=0, minutes=60, method="transcode")
    play(conn, "bob", "Film B", start=30, minutes=60, method="transcode")
    play(conn, "carol", "Film C", start=45, minutes=10, method="direct_play")
    play(conn, "dave", "Film D", start=200, minutes=10, method="direct_stream")
    best = watch(conn)["concurrent"]
    assert best["streams"] == {"count": 3, "at": (T0 + timedelta(minutes=45)).isoformat()}
    assert best["transcode"] == {"count": 2, "at": (T0 + timedelta(minutes=30)).isoformat()}
    assert best["direct_play"]["count"] == 1 and best["direct_stream"]["count"] == 1


def test_streams_seen_by_the_same_poll_count_as_together(conn):
    play(conn, "alice", "Film A", start=0, minutes=0)  # seen once: start and last seen match
    play(conn, "bob", "Film B", start=0, minutes=0)
    assert watch(conn)["concurrent"]["streams"]["count"] == 2


def test_imported_plays_back_to_back_are_not_at_once(conn):
    play(conn, "alice", "Some Show - One", kind="episode", start=0, minutes=30, imported=1)
    play(conn, "alice", "Some Show - Two", kind="episode", start=30, minutes=30, imported=1)
    play(conn, "bob", "Film B", start=10, minutes=0, imported=1)  # imported without a length
    data = watch(conn)
    assert data["concurrent"]["streams"]["count"] == 1
    assert data["total_plays"] == 3


def test_a_play_from_the_day_before_still_counts_while_it_runs(conn):
    play(conn, "alice", "Late Film", start=-13 * 60, minutes=120)  # 23:00 to 01:00
    play(conn, "bob", "Night Film", start=-12 * 60 + 10, minutes=20)  # 00:10
    data = watch(conn)
    assert data["total_plays"] == 1  # only the one that started in the range
    assert data["concurrent"]["streams"]["count"] == 2
    assert data["concurrent"]["streams"]["at"] == (T0 - timedelta(minutes=710)).isoformat()


def test_nothing_played(conn):
    data = watch(conn)
    assert data["recent"] == [] and data["libraries"] == [] and data["users"] == []
    assert data["concurrent"]["streams"] == {"count": 0, "at": None}


def test_one_person_sees_only_their_own_and_no_popular_lists(conn):
    play(conn, "alice", "Film A", library="Movies")
    play(conn, "bob", "Film B", start=10, library="Movies")
    data = watch(conn, only_user="ALICE")
    assert data["movies"] == {"watched": [{"name": "Film A", "count": 1}], "popular": []}
    assert [r["user"] for r in data["recent"]] == ["alice"]
    assert data["users"] == [{"name": "alice", "count": 1}]
    assert data["libraries"] == [{"name": "Movies", "count": 1}]
    assert data["concurrent"]["streams"]["count"] == 1


def test_the_poller_keeps_the_library_plex_names(tmp_path):
    conn = connect(tmp_path / "h.db")
    migrate(conn)
    store = ServerStore(conn, TokenCipher(tmp_path / "h.key"))
    store.add("plex", "Plex", "http://plex", TOKEN)
    sessions = {"MediaContainer": {"Metadata": [
        {"type": "movie", "title": "A Film", "sessionKey": "1", "librarySectionTitle": "Movies",
         "User": {"title": "bob"}, "Player": {"title": "Phone", "platform": "Android"}},
        {"type": "movie", "title": "Another", "sessionKey": "2",
         "User": {"title": "bob"}, "Player": {"title": "Phone", "platform": "Android"}},
    ]}}
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json=sessions))
    poll_once(conn, store.cipher, transport, now=T0)
    assert dict(conn.execute("SELECT title, library FROM history")) == {
        "A Film": "Movies", "Another": ""}


def test_endpoint(client):
    body = client.get("/api/stats/watch").json()
    assert body["movies"] == {"watched": [], "popular": []}
    assert set(body["concurrent"]) == {"streams", "direct_play", "direct_stream", "transcode"}
    assert client.get("/api/stats/watch?start=2026-02-01&end=2026-01-01").status_code == 422


# ---- Emby and Jellyfin: the library is looked up from the item's parents ----

PARENTS = [
    {"Type": "Season", "Name": "Season 1"}, {"Type": "Series", "Name": "Some Show"},
    {"Type": "CollectionFolder", "CollectionType": "tvshows", "Name": "TV Shows"},
    {"Type": "UserRootFolder", "Name": "Media Folders"},
]


def emby_playing(item_id="i1", user_id="u1"):
    return {"Id": "s1", "UserName": "carol", "UserId": user_id, "DeviceName": "TV",
            "Client": "Emby Web", "PlayState": {"PlayMethod": "DirectPlay"},
            "NowPlayingItem": {"Id": item_id, "Name": "Pilot", "SeriesName": "Some Show",
                               "Type": "Episode"}}


@pytest.fixture
def lookups():
    """A stand-in Emby or Jellyfin that counts the reads of an item's parents."""
    from horus_media.clients import emby
    emby.forget_libraries()
    state = {"sessions": [emby_playing()], "parents": httpx.Response(200, json=PARENTS),
             "asked": []}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/Sessions":
            return httpx.Response(200, json=state["sessions"])
        state["asked"].append((request.method, request.url.path, dict(request.url.params)))
        answer = state["parents"]
        if isinstance(answer, Exception):
            raise answer
        return answer

    state["transport"] = httpx.MockTransport(handler)
    yield state
    emby.forget_libraries()


@pytest.mark.parametrize("kind", ["emby", "jellyfin"])
def test_library_is_read_once_per_item(lookups, kind):
    from horus_media.clients import make_client
    client = make_client(kind, "Box", "http://box", TOKEN, transport=lookups["transport"])
    assert client.get_sessions()[0].library == "TV Shows"
    assert client.get_sessions()[0].library == "TV Shows"
    assert lookups["asked"] == [("GET", "/Items/i1/Ancestors", {"UserId": "u1"})]
    lookups["sessions"] = [emby_playing(item_id="i2")]
    client.get_sessions()
    assert len(lookups["asked"]) == 2


def test_no_library_when_the_server_names_none_or_refuses(lookups):
    from horus_media.clients import make_client
    client = make_client("emby", "Box", "http://box", TOKEN, transport=lookups["transport"])
    lookups["parents"] = httpx.Response(200, json=[{"Type": "Folder", "Name": "TV"}])
    assert client.get_sessions()[0].library is None
    lookups["sessions"] = [emby_playing(item_id="i2")]
    lookups["parents"] = httpx.Response(404)
    assert client.get_sessions()[0].library is None
    assert client.get_sessions()[0].library is None
    assert len(lookups["asked"]) == 2  # a refusal is remembered too


def test_no_lookup_without_a_viewer_or_with_an_odd_item_id(lookups):
    from horus_media.clients import make_client
    client = make_client("emby", "Box", "http://box", TOKEN, transport=lookups["transport"])
    lookups["sessions"] = [emby_playing(user_id=""), emby_playing(item_id="../Users")]
    assert [s.library for s in client.get_sessions()] == [None, None]
    assert lookups["asked"] == []


def test_a_lookup_that_fails_is_tried_again_and_fills_the_play_in_later(lookups, tmp_path):
    conn = connect(tmp_path / "h.db")
    migrate(conn)
    store = ServerStore(conn, TokenCipher(tmp_path / "h.key"))
    store.add("emby", "Emby", "http://emby", TOKEN)
    lookups["parents"] = httpx.ConnectError("down")
    poll_once(conn, store.cipher, lookups["transport"], now=T0)
    assert conn.execute("SELECT library FROM history").fetchone()[0] == ""
    lookups["parents"] = httpx.Response(200, json=PARENTS)
    poll_once(conn, store.cipher, lookups["transport"], now=T0 + timedelta(seconds=30))
    assert conn.execute("SELECT library, COUNT(*) FROM history").fetchone()[:] == ("TV Shows", 1)
    lookups["parents"] = httpx.Response(200, json=[])  # a later empty answer does not wipe it
    poll_once(conn, store.cipher, lookups["transport"], now=T0 + timedelta(seconds=60))
    assert conn.execute("SELECT library FROM history").fetchone()[0] == "TV Shows"
