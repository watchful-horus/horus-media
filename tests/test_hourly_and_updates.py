from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient

from horus_media import app_settings, maintenance
from horus_media.config import DEFAULT_UPDATE_URL
from horus_media.crypto import TokenCipher
from horus_media.db import connect, migrate
from horus_media.main import create_app
from horus_media.stats import HOURLY_MAX_DAYS, compute_stats
from horus_media.store import ServerStore

from .conftest import TOKEN


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("HORUS_DB_PATH", str(tmp_path / "horus.db"))
    path = tmp_path / "horus.db"
    conn = connect(path)
    migrate(conn)
    store = ServerStore(conn, TokenCipher.for_db(path))
    store.add("plex", "Plex", "http://plex", TOKEN)
    store.add("emby", "Emby", "http://emby", TOKEN)
    return path, conn


def add_play(conn, server_id, started: datetime, method="direct_play"):
    conn.execute(
        "INSERT INTO history (server_id, session_key, user, title, media_type, device, platform, "
        "play_method, started_at, last_seen_at, ended_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (server_id, "k", "u", "t", "movie", "d", "p", method, started.isoformat(),
         started.isoformat(), started.isoformat()))


# --- hourly stats ---------------------------------------------------------------------------

def test_hourly_series_cover_every_hour_and_count_plays(db):
    _, conn = db
    utc = ZoneInfo("UTC")
    with conn:
        add_play(conn, 1, datetime(2026, 3, 10, 14, 5, tzinfo=UTC))
        add_play(conn, 1, datetime(2026, 3, 10, 14, 55, tzinfo=UTC), "transcode")
        add_play(conn, 2, datetime(2026, 3, 10, 20, 0, tzinfo=UTC), "direct_stream")
    data = compute_stats(conn, date(2026, 3, 10), date(2026, 3, 11), utc, hourly=True)
    hours = data["plays_per_hour"]["hours"]
    assert len(hours) == 48 and len(set(hours)) == 48  # two whole days, no gaps, no repeats
    assert hours[0].startswith("2026-03-10T00:00") and hours[-1].startswith("2026-03-11T23:00")
    plex, emby = data["plays_per_hour"]["series"]
    assert plex["server"] == "Plex" and plex["data"][14] == 2 and sum(plex["data"]) == 2
    assert emby["data"][20] == 1 and sum(emby["data"]) == 1
    by_method = {m["name"]: m["data"] for m in data["methods_per_hour"]}
    assert by_method["transcode"][14] == 1 and by_method["direct_play"][14] == 1
    assert by_method["direct_stream"][20] == 1
    assert sum(sum(m["data"]) for m in data["methods_per_hour"]) == data["total_plays"] == 3


def test_hours_watched_per_day_and_hour_follow_the_plays(db):
    _, conn = db
    utc = ZoneInfo("UTC")

    def play(server_id, started, minutes, imported=0):
        seen = (started + timedelta(minutes=minutes)).isoformat()
        conn.execute(
            "INSERT INTO history (server_id, session_key, user, title, media_type, device, "
            "platform, play_method, started_at, last_seen_at, ended_at, imported) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (server_id, f"k{started.isoformat()}", "u", "t", "movie", "d", "p", "direct_play",
             started.isoformat(), seen, seen, imported))

    with conn:
        play(1, datetime(2026, 3, 10, 14, 5, tzinfo=UTC), 90)
        play(1, datetime(2026, 3, 10, 23, 30, tzinfo=UTC), 60)   # counted where it started
        play(2, datetime(2026, 3, 11, 20, 0, tzinfo=UTC), 30)
        play(2, datetime(2026, 3, 11, 21, 0, tzinfo=UTC), 24 * 60)  # left on: at most 12 hours
        play(2, datetime(2026, 3, 11, 22, 0, tzinfo=UTC), 120, imported=1)  # imported with a length
        play(2, datetime(2026, 3, 11, 22, 30, tzinfo=UTC), 0, imported=1)  # imported, no length
    data = compute_stats(conn, date(2026, 3, 10), date(2026, 3, 11), utc, hourly=True)
    plex, emby = data["plays_per_day"]["watched"]
    assert (plex["server"], plex["data"]) == ("Plex", [2.5, 0])
    assert emby["data"] == [0, 14.5]
    assert (data["total_plays"], data["total_hours"], data["imported_plays"]) == (6, 17.0, 1)
    by_hour = data["plays_per_hour"]["watched"]
    assert by_hour[0]["data"][14] == 1.5 and by_hour[0]["data"][23] == 1.0
    assert by_hour[1]["data"][24 + 20] == 0.5 and sum(by_hour[1]["data"]) == 14.5
    assert "plays_per_hour" not in compute_stats(conn, date(2026, 3, 10), date(2026, 3, 10), utc)


def test_hourly_data_only_when_asked_for(db):
    _, conn = db
    data = compute_stats(conn, date(2026, 3, 10), date(2026, 3, 10), ZoneInfo("UTC"))
    assert "plays_per_hour" not in data and "methods_per_hour" not in data


def test_hours_follow_the_time_zone_through_daylight_saving(db):
    _, conn = db
    la = ZoneInfo("America/Los_Angeles")
    # 2026-11-01 has 25 hours in Los Angeles: the clocks go back at 2am.
    with conn:
        add_play(conn, 1, datetime(2026, 11, 1, 9, 30, tzinfo=UTC))   # 02:30 PST, the second 1am hour
        add_play(conn, 1, datetime(2026, 11, 1, 8, 30, tzinfo=UTC))   # 01:30 PDT, the first 1am hour
    data = compute_stats(conn, date(2026, 11, 1), date(2026, 11, 1), la, hourly=True)
    hours = data["plays_per_hour"]["hours"]
    assert len(hours) == 25 and len(set(hours)) == 25  # the repeated 1am hour is two buckets
    counts = data["plays_per_hour"]["series"][0]["data"]
    assert sum(counts) == 2 and max(counts) == 1  # each play lands in its own bucket


def test_stats_endpoint_hourly_limits(db):
    client = TestClient(create_app())
    today = date.today()
    ok = client.get("/api/stats", params={"start": (today - timedelta(days=89)).isoformat(),
                                          "end": today.isoformat(), "hourly": "true"})
    assert ok.status_code == 200 and len(ok.json()["plays_per_hour"]["hours"]) >= 90 * 24 - 2
    too_long = client.get("/api/stats", params={"start": (today - timedelta(days=90)).isoformat(),
                                                "end": today.isoformat(), "hourly": "true"})
    assert too_long.status_code == 422 and str(HOURLY_MAX_DAYS) in too_long.json()["detail"]
    # The same long range is fine without the hourly view.
    assert client.get("/api/stats", params={"start": (today - timedelta(days=200)).isoformat(),
                                            "end": today.isoformat()}).status_code == 200
    assert "plays_per_hour" not in client.get("/api/stats").json()


# --- update address -------------------------------------------------------------------------

RELEASE = {"tag_name": "v9.1.0", "html_url": "https://example.test/releases/9.1.0"}


def release_app(seen):
    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json=RELEASE)

    return TestClient(create_app(transport=httpx.MockTransport(handler)))


def test_update_address_is_validated_and_saved(db, monkeypatch):
    monkeypatch.delenv("HORUS_UPDATE_URL", raising=False)
    client = TestClient(create_app())
    assert client.get("/api/settings").json()["settings"]["update_url"] == DEFAULT_UPDATE_URL
    client.put("/api/settings", json={"update_url": ""})
    assert client.get("/api/update-check").json() == {"configured": False}
    for bad in ("ftp://example.test/x", "javascript:alert(1)", "example.test/latest",
                "http://has space.test", "https://" + "a" * 600):
        assert client.put("/api/settings", json={"update_url": bad}).status_code == 422, bad
    r = client.put("/api/settings", json={"update_url": "  https://example.test/latest  "})
    assert r.status_code == 200
    body = client.get("/api/settings").json()
    assert body["settings"]["update_url"] == "https://example.test/latest"  # trimmed
    assert body["info"]["update_source_configured"] is True
    assert body["info"]["update_url_from_env"] is False


def test_check_for_updates_uses_the_saved_address(db, monkeypatch):
    monkeypatch.delenv("HORUS_UPDATE_URL", raising=False)
    seen: list[str] = []
    client = release_app(seen)
    client.put("/api/settings", json={"update_url": ""})
    assert client.get("/api/update-check").json() == {"configured": False}
    assert seen == []  # nothing is contacted until an address is set
    client.put("/api/settings", json={"update_url": "https://example.test/latest"})
    result = client.get("/api/update-check").json()
    assert result["latest"] == "9.1.0" and result["newer"] is True
    assert seen == ["https://example.test/latest"]
    assert client.get("/api/settings").json()["info"]["update_latest"] == "9.1.0"


def test_environment_address_wins_over_the_saved_one(db, monkeypatch):
    monkeypatch.setenv("HORUS_UPDATE_URL", "https://env.example.test/latest")
    seen: list[str] = []
    client = release_app(seen)
    client.put("/api/settings", json={"update_url": "https://saved.example.test/latest"})
    assert client.get("/api/settings").json()["info"]["update_url_from_env"] is True
    client.get("/api/update-check")
    assert seen == ["https://env.example.test/latest"]


def test_daily_check_uses_the_saved_address_and_stops_when_turned_off(db, monkeypatch):
    path, conn = db
    monkeypatch.delenv("HORUS_UPDATE_URL", raising=False)
    calls: list[str] = []
    transport = httpx.MockTransport(lambda r: calls.append(str(r.url)) or httpx.Response(
        200, json={"tag_name": "2.0"}))
    now = datetime(2026, 3, 10, tzinfo=UTC)
    cfg = app_settings.update(conn, {"update_url": "https://example.test/latest", "update_check": False})
    maintenance.run(conn, path, cfg, now, transport)
    assert calls == []  # switched off: nothing is contacted
    cfg = app_settings.update(conn, {"update_check": True})
    maintenance.run(conn, path, cfg, now, transport)
    assert calls == ["https://example.test/latest"]


def test_daily_update_check_waits_for_the_chosen_time(db):
    path, conn = db
    calls: list[str] = []
    transport = httpx.MockTransport(lambda r: calls.append(str(r.url)) or httpx.Response(
        200, json={"tag_name": "2.0"}))
    cfg = app_settings.update(conn, {"update_url": "https://example.test/latest",
                                     "update_check_time": "04:00", "timezone": "UTC"})
    day = datetime(2026, 3, 10, tzinfo=UTC)
    maintenance.run(conn, path, cfg, day + timedelta(hours=1), transport)
    assert len(calls) == 1  # nothing recorded yet: the first look is at once
    maintenance.run(conn, path, cfg, day + timedelta(hours=3), transport)
    assert len(calls) == 1  # 04:00 has not come round again
    maintenance.run(conn, path, cfg, day + timedelta(hours=4, minutes=1), transport)
    assert len(calls) == 2  # 04:00 passed since the last look
    maintenance.run(conn, path, cfg, day + timedelta(hours=20), transport)
    assert len(calls) == 2  # once per day
    maintenance.run(conn, path, cfg, day + timedelta(days=1, hours=4, minutes=1), transport)
    assert len(calls) == 3


def test_update_check_time_is_validated(db):
    _, conn = db
    for bad in ("4pm", "24:00", "04:60", "", "4:00"):
        with pytest.raises(ValueError):
            app_settings.update(conn, {"update_check_time": bad})
        with pytest.raises(ValueError):
            app_settings.update(conn, {"backup_time": bad})
    assert app_settings.update(conn, {"update_check_time": " 06:30 "}).update_check_time == "06:30"
