from datetime import datetime
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ServerType = Literal["plex", "emby", "jellyfin"]
PlayMethod = Literal["direct_play", "direct_stream", "transcode"]
PlayState = Literal["playing", "paused", "buffering"]  # buffering: Plex only


class Session(BaseModel):
    session_key: str = ""  # stable while one play lasts; used to tell plays apart in history
    server: str
    user: str
    title: str
    episode: str | None = None  # "S1:E1" for a TV episode, otherwise None
    media_type: str
    device: str
    platform: str
    play_method: PlayMethod
    bandwidth_kbps: int | None = None
    progress_percent: float | None = None
    state: PlayState
    poster: str | None = None  # server-relative image path; fetched via the poster proxy
    # Detail shown on the activity card, already worded for display (e.g. "Direct Play (H264 720p)").
    product: str | None = None
    quality: str | None = None
    container: str | None = None
    video: str | None = None
    audio: str | None = None
    subtitle: str | None = None
    location: str | None = None
    position_ms: int | None = None
    duration_ms: int | None = None
    # How fast the server converts compared with playback: 1.0 keeps up, below 1.0 falls behind.
    # None when nothing is converted, the server does not say, converting is paused (below),
    # or the server reports 0: Plex does that for a moment each time it starts a new burst,
    # before it has measured anything, so 0 is "not known yet" and never a rate.
    transcode_speed: float | None = None
    # The server has paused converting because it is far enough ahead of playback. The speed it
    # reports then (Plex says 0) is not a rate of anything, so no speed is given.
    transcode_throttled: bool = False
    transcode_reason: str | None = None  # why it is converted, in words (Emby only)
    direct_play_failed: bool = Field(False, exclude=True)  # Emby fell back after an error
    # How far into the file the server has converted so far (Emby). Emby reports no speed, so
    # the poller works one out from how far this moves between two polls (see problems.py).
    transcoded_ms: int | None = Field(None, exclude=True)
    # False for a server that never says when a conversion is resting (Jellyfin): the poller
    # then judges that itself from how far the conversion is ahead of the player.
    throttle_reported: bool = Field(True, exclude=True)

    @model_validator(mode="after")
    def _no_speed_while_paused_ahead(self):
        if self.transcode_throttled or (self.transcode_speed is not None
                                        and self.transcode_speed <= 0):
            self.transcode_speed = None
        return self
    # Playback problems Horus has confirmed for this stream (see problems.py); filled in for
    # the Activity page, empty straight from a client.
    problems: list[str] = []
    # The server's own id for this stream, used to stop it. Never sent to the browser.
    native_id: str = Field("", exclude=True)
    # The library the item is in, when the server names it with the session (Plex does;
    # Emby and Jellyfin do not). Kept with the play for the watch statistics.
    library: str | None = Field(None, exclude=True)


class StopIn(BaseModel):
    server_id: int
    session_key: str = Field(min_length=1, max_length=200)
    reason: str = Field("", max_length=200)  # optional message shown to the viewer

    @field_validator("reason")
    @classmethod
    def _tidy(cls, v: str) -> str:
        return v.strip()


class HistoryRecord(BaseModel):
    """One finished play read from a server's own history (for the optional past-history import)."""

    key: str  # stable per play on that server, so re-importing never duplicates
    user: str
    title: str
    media_type: str
    device: str = "Unknown"
    platform: str = "Unknown"
    play_method: str = "unknown"
    started_at: datetime
    duration_seconds: int = 0
    date_only: bool = False  # the server gave only a date; the time of day is made up on import
    # started_at is the server's own clock time, and its date is the UTC day the server listed
    # the play under: the import turns it into a real time with Horus's time zone
    wall_clock: bool = False


def _server_name(v: str) -> str:
    v = v.strip()
    if not v:
        raise ValueError("Name cannot be empty")
    return v


def _server_url(v: str) -> str:
    """A media server's address: http or https with a host, and nothing odd in it."""
    v = v.strip()
    try:
        parts = urlsplit(v)
        scheme, host = parts.scheme.lower(), parts.hostname
    except ValueError:
        scheme, host = "", None
    if scheme not in ("http", "https") or not host or any(c.isspace() for c in v):
        raise ValueError("The address must start with http:// or https:// and name a server")
    return v


class ServerIn(BaseModel):
    type: ServerType
    name: str = Field(min_length=1, max_length=80)
    url: str = Field(min_length=1, max_length=2048)
    token: str = Field(min_length=1, max_length=4096)

    _name = field_validator("name")(_server_name)
    _url = field_validator("url")(_server_url)


class ServerRenameIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)

    _name = field_validator("name")(_server_name)


class ServerTestIn(BaseModel):
    type: ServerType
    url: str = Field(min_length=1, max_length=2048)
    token: str = Field(min_length=1, max_length=4096)

    _url = field_validator("url")(_server_url)


class ServerOut(BaseModel):
    """Public view of a server. Deliberately has no token field."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    type: ServerType
    name: str
    url: str
    created_at: str


class TestResult(BaseModel):
    ok: bool
    server_name: str | None = None
    version: str | None = None
    error: str | None = None


class ServerActivity(BaseModel):
    """Live sessions for one server; `ok` is False when it could not be reached."""

    id: int
    name: str
    type: ServerType
    ok: bool
    error: str | None = None
    sessions: list[Session] = []


class Activity(BaseModel):
    servers: list[ServerActivity]
    sessions: list[Session]


class PlexLinkStart(BaseModel):
    pin_id: int
    auth_url: str


class PlexConnection(BaseModel):
    url: str
    local: bool


class PlexResource(BaseModel):
    id: str
    name: str
    owned: bool
    connections: list[PlexConnection]


class PlexLinkStatus(BaseModel):
    status: Literal["pending", "done", "expired"]
    servers: list[PlexResource] = []


class PlexLinkAdd(BaseModel):
    resource_id: str
    url: str
