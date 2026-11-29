import httpx
import pytest
from fastapi.testclient import TestClient

from horus_media.main import create_app

TOKEN = "SECRET-TOKEN-abc123"

PLEX_IDENTITY = {"MediaContainer": {"machineIdentifier": "x", "version": "1.41.0"}}
PLEX_SESSIONS = {"MediaContainer": {"size": 2, "Metadata": [
    {"type": "episode", "title": "Pilot", "grandparentTitle": "Some Show",
     "duration": 2_000_000, "viewOffset": 500_000,
     "User": {"title": "alice"},
     "Player": {"title": "Living Room TV", "platform": "Roku", "state": "playing"},
     "Session": {"bandwidth": 8000},
     "TranscodeSession": {"videoDecision": "transcode", "audioDecision": "copy"}},
    {"type": "movie", "title": "A Film", "duration": 1000, "viewOffset": 100,
     "User": {"title": "bob"},
     "Player": {"title": "Phone", "platform": "Android", "state": "paused"},
     "Session": {"bandwidth": 3000}},
]}}
EMBY_INFO = {"ServerName": "EmbyBox", "Version": "4.8.0.0"}
EMBY_SESSIONS = [
    {"UserName": "carol", "DeviceName": "Chrome", "Client": "Emby Web",
     "NowPlayingItem": {"Name": "Ep 1", "SeriesName": "Other Show", "Type": "Episode",
                        "RunTimeTicks": 10_000_000_000},
     "PlayState": {"PlayMethod": "Transcode", "PositionTicks": 2_500_000_000, "IsPaused": True},
     "TranscodingInfo": {"Bitrate": 4_000_000}},
    {"UserName": "dave", "DeviceName": "TV", "Client": "Emby for Android TV"},
]


def fake_servers(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    sent = request.headers.get("x-plex-token") or request.headers.get("x-emby-token")
    if sent != TOKEN:
        return httpx.Response(401)
    if path == "/identity":
        return httpx.Response(200, json=PLEX_IDENTITY)
    if path == "/status/sessions":
        return httpx.Response(200, json=PLEX_SESSIONS)
    if path == "/System/Info/Public":
        return httpx.Response(200, json=EMBY_INFO)
    if path == "/Sessions":
        return httpx.Response(200, json=EMBY_SESSIONS)
    return httpx.Response(404)


@pytest.fixture
def transport():
    return httpx.MockTransport(fake_servers)


@pytest.fixture
def client(tmp_path, monkeypatch, transport):
    monkeypatch.setenv("HORUS_DB_PATH", str(tmp_path / "horus.db"))
    return TestClient(create_app(transport=transport))


@pytest.fixture(autouse=True)
def data_stays_in_a_temp_folder(tmp_path, monkeypatch):
    """Without HORUS_DB_PATH the app opens ./data/horus.db, which on a developer's machine is
    their real data. Every test gets its own folder; a test may still choose another path."""
    monkeypatch.setenv("HORUS_DB_PATH", str(tmp_path / "horus.db"))


@pytest.fixture(autouse=True)
def login_off_by_default(monkeypatch):
    """Most tests exercise features, not the login. The auth tests switch it back on."""
    monkeypatch.setenv("HORUS_AUTH_DISABLED", "1")


@pytest.fixture(autouse=True)
def test_client_host_is_known(monkeypatch):
    """The test client calls the app as "testserver". Without a login Horus only answers to an
    IP address or a listed name; the host-check tests change this themselves."""
    monkeypatch.setenv("HORUS_ALLOWED_HOSTS", "testserver")


@pytest.fixture(autouse=True)
def cheap_password_hashing(monkeypatch):
    """The real scrypt settings take about a quarter of a second per password, which adds up
    over the suite. test_hardening.py checks the real ones."""
    from horus_media import auth

    monkeypatch.setattr(auth, "_SCRYPT", {"n": 2**4, "r": 8, "p": 1})
    monkeypatch.setattr(auth, "_DUMMY", None)


@pytest.fixture(autouse=True)
def live_activity_is_always_fresh(monkeypatch):
    """Pages reuse a live result for a few seconds. Tests change what the fake servers say
    from one call to the next, so they ask every time; test_upkeep.py checks the reuse."""
    from horus_media import activity

    monkeypatch.setattr(activity, "LIVE_MAX_AGE", 0.0)
    activity.forget_live()


@pytest.fixture(autouse=True)
def no_remembered_streams():
    """The poller remembers playing streams between polls to spot playback problems, and which
    servers it has read. Each test starts with nothing remembered."""
    from horus_media import poller

    poller.forget()


@pytest.fixture(autouse=True)
def no_background_thread(monkeypatch):
    """A test that starts the app for real (`with TestClient(...)`) would also start the
    background thread, whose daily update check calls GitHub. Tests never touch the network,
    and the poller and housekeeping are tested by calling them directly."""
    monkeypatch.setattr("horus_media.main.run_forever", lambda stop: None)


NETWORK_ATTEMPTS: list[str] = []


@pytest.fixture(autouse=True)
def no_real_network(monkeypatch):
    """Nothing in the suite may leave this machine. A request without a fake transport (the
    daily update check in housekeeping, say) fails like an unplugged cable instead of calling
    GitHub, whose limit for requests without a login is shared by everything at one address."""
    def refuse(self, request):
        NETWORK_ATTEMPTS.append(str(request.url.host))
        raise httpx.ConnectError("tests do not use the network", request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
