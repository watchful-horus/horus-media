import ipaddress
import logging
import re
from datetime import UTC, datetime

import httpx

from ..models import HistoryRecord, PlayMethod, Session
from .base import ConnectionResult, MediaServer
from .display import channels, episode_label, rate, resolution, with_label, words

log = logging.getLogger(__name__)
POSTER_PATH = re.compile(r"^/Items/[0-9A-Za-z]+/Images/Primary$")
SESSION_ID = re.compile(r"^[0-9A-Za-z_-]+$")
ITEM_ID = re.compile(r"^[0-9A-Za-z-]+$")
TICKS_PER_MS = 10_000
# The library each item is in, by server address and item id, so a server is asked once per
# item and not on every read. None means the server answered and named no library.
_libraries: dict[tuple[str, str], str | None] = {}
LIBRARIES_KEPT = 2000
LIBRARY_PAGE = 500
LIBRARY_KINDS = {"Movie": "movie", "Series": "show"}


def forget_libraries() -> None:
    _libraries.clear()
HISTORY_DAYS = 3650


def _poster(item: dict) -> str | None:
    """Series poster for episodes, otherwise the item's own primary image."""
    if item.get("SeriesId") and item.get("SeriesPrimaryImageTag"):
        return f"/Items/{item['SeriesId']}/Images/Primary"
    if (item.get("ImageTags") or {}).get("Primary") and item.get("Id"):
        return f"/Items/{item['Id']}/Images/Primary"
    if item.get("PrimaryImageItemId"):
        return f"/Items/{item['PrimaryImageItemId']}/Images/Primary"
    return None


# Emby's reasons for converting a stream, in plain words. Unknown ones are shown spaced out.
REASONS = {
    "ContainerBitrateExceedsLimit": "Bitrate over the player's limit",
    "DirectPlayError": "Direct play failed",
    "ContainerNotSupported": "Container not supported",
    "VideoCodecNotSupported": "Video codec not supported",
    "AudioCodecNotSupported": "Audio codec not supported",
    "SubtitleCodecNotSupported": "Subtitle format not supported",
    "VideoBitrateNotSupported": "Video bitrate not supported",
    "AudioBitrateNotSupported": "Audio bitrate not supported",
    "VideoResolutionNotSupported": "Resolution not supported",
    "VideoRangeNotSupported": "HDR not supported",
    "VideoRangeTypeNotSupported": "HDR not supported",
    "AudioChannelsNotSupported": "Audio channels not supported",
}


def _reason_text(reasons: list) -> str | None:
    words = [REASONS.get(r) or re.sub(r"(?<=[a-z])(?=[A-Z])", " ", r).capitalize()
             for r in reasons if isinstance(r, str) and r]
    return ", ".join(words) or None


def _transcode_health(ti: dict, item: dict) -> dict:
    """Why Emby converts the stream, whether it is pausing because it is far enough ahead, how
    far it has got, and (from servers that report a frame rate) how fast: frames converted per
    second against the file's own frame rate (1.0 = as fast as playback)."""
    reasons = ti.get("TranscodeReasons") or []
    if isinstance(reasons, str):  # some versions send one comma-separated string
        reasons = [r.strip() for r in reasons.split(",")]
    out: dict = {"transcode_reason": _reason_text(reasons),
                 "direct_play_failed": "DirectPlayError" in reasons}
    video = next((x for x in item.get("MediaStreams") or [] if x.get("Type") == "Video"), {})
    source_fps = video.get("RealFrameRate") or video.get("AverageFrameRate")
    fps, done = ti.get("Framerate"), ti.get("CompletionPercentage")
    converting_video = ti.get("IsVideoDirect") is False
    if not converting_video or (done is not None and done >= 100):
        return out
    # A number (seen: 100) while Emby waits for the player to catch up, nothing while it works.
    out["transcode_throttled"] = bool(ti.get("CurrentThrottle"))
    reached = ti.get("TranscodingPositionTicks")
    if isinstance(reached, int | float) and not isinstance(reached, bool) and reached >= 0:
        out["transcoded_ms"] = int(reached) // TICKS_PER_MS
    if fps and source_fps:
        out["transcode_speed"] = round(fps / source_fps, 2)
    return out


def _source_bitrate(item: dict) -> int | None:
    """Best-effort bits/s for direct play/stream, where Emby reports no live rate."""
    if item.get("Bitrate"):
        return item["Bitrate"]
    for source in item.get("MediaSources") or []:
        if source.get("Bitrate"):
            return source["Bitrate"]
    total = sum(st.get("BitRate") or 0 for st in item.get("MediaStreams") or [])
    return total or None


def _location(endpoint: str | None) -> str | None:
    if not endpoint:
        return None
    host = endpoint.rsplit(":", 1)[0] if endpoint.count(":") == 1 else endpoint
    host = host.strip("[]").removeprefix("::ffff:")
    try:
        private = ipaddress.ip_address(host).is_private
    except ValueError:
        return host
    return f"{'LAN' if private else 'WAN'}: {host}"


def _row_time(row: dict) -> datetime | None:
    raw = row.get("DateCreated") or row.get("Time") or row.get("date")
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _date_only(row: dict) -> bool:
    raw = row.get("DateCreated") or row.get("Time") or row.get("date")
    return bool(raw) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(raw).strip()) is not None


def _method(text: str) -> str:
    lowered = text.lower()
    if "transcode" in lowered:
        return "transcode"
    if "directstream" in lowered.replace(" ", ""):
        return "direct_stream"
    if "directplay" in lowered.replace(" ", ""):
        return "direct_play"
    return "unknown"


def _language(stream: dict) -> str:
    return stream.get("Language") or "Unknown"


class EmbyClient(MediaServer):
    def _headers(self, token: str) -> dict[str, str]:
        return {"X-Emby-Token": token, "Accept": "application/json"}

    def test_connection(self) -> ConnectionResult:
        info = self._get("/System/Info/Public")
        return ConnectionResult(info.get("ServerName") or self.name, info.get("Version"))

    def stop_session(self, native_id: str, reason: str = "") -> None:
        if not SESSION_ID.fullmatch(native_id):
            raise ValueError("unexpected session id")
        if reason:  # best effort: a message that cannot be shown must not stop the stop
            try:
                self._http.post(f"/Sessions/{native_id}/Message",
                                json={"Header": "Playback stopped", "Text": reason, "TimeoutMs": 8000})
            except httpx.HTTPError:
                log.debug("%s: could not show the stop message", self.name)
        resp = self._http.post(f"/Sessions/{native_id}/Playing/Stop")
        log.debug("%s POST /Sessions/<id>/Playing/Stop -> %d", self.name, resp.status_code)
        resp.raise_for_status()

    def get_sessions(self) -> list[Session]:
        return [self._normalise(s) for s in self._get("/Sessions") if s.get("NowPlayingItem")]

    def get_history(self) -> list[HistoryRecord]:
        """Plays recorded by the Playback Reporting plugin. Raises LookupError if it is not
        installed (or the key is not an administrator's)."""
        try:
            users = self._get("/user_usage_stats/user_list")
        except httpx.HTTPStatusError as e:
            if e.response.status_code in (400, 401, 403, 404, 500):
                raise LookupError("Playback Reporting plugin not available") from e
            raise
        records: list[HistoryRecord] = []
        for user in users:
            rows = self._get("/user_usage_stats/UserPlaylist", {
                "user_id": user.get("id"), "aggregate_data": "false", "days": HISTORY_DAYS,
                "end_date": datetime.now(UTC).date().isoformat(),
            })
            for row in rows if isinstance(rows, list) else []:
                started = _row_time(row)
                if started is None:
                    continue
                name = row.get("ItemName") or row.get("Name") or ""
                method = str(row.get("PlaybackMethod") or row.get("PlayMethod") or "")
                records.append(HistoryRecord(
                    key=f"{row.get('rowid') or row.get('RowId') or row.get('ItemId') or name}:"
                        f"{started.isoformat()}",
                    user=row.get("user_name") or user.get("name") or "Unknown",
                    title=name,
                    media_type=str(row.get("ItemType") or row.get("Type") or "unknown").lower(),
                    device=row.get("DeviceName") or "Unknown",
                    platform=row.get("ClientName") or "Unknown",
                    play_method=_method(method),
                    started_at=started,
                    duration_seconds=int(row.get("PlayDuration") or row.get("Duration") or 0),
                    date_only=_date_only(row),
                ))
        return records

    def library_titles(self) -> list[tuple[str, str, str]]:
        """The films and shows in every library, a page at a time. Read-only. Libraries are
        listed as one person sees them, so an administrator is asked for (they see them all)."""
        users = self._get("/Users")
        admins = [u for u in users if (u.get("Policy") or {}).get("IsAdministrator")]
        user_id = str((admins or users)[0]["Id"])
        titles: list[tuple[str, str, str]] = []
        for view in self._get(f"/Users/{user_id}/Views").get("Items", []):
            # Film, show and mixed libraries only: a collections view lists box sets whatever
            # is asked for, and channels, music and photos hold neither films nor shows.
            if view.get("Type") != "CollectionFolder" or \
                    view.get("CollectionType") not in ("movies", "tvshows", None):
                continue
            start = 0
            while True:
                page = self._get("/Items", {
                    "UserId": user_id, "ParentId": view.get("Id"), "Recursive": "true",
                    "IncludeItemTypes": "Movie,Series", "StartIndex": start,
                    "Limit": LIBRARY_PAGE,
                })
                items = page.get("Items", [])
                titles += [(view.get("Name") or "", LIBRARY_KINDS[item.get("Type")], item["Name"])
                           for item in items
                           if item.get("Type") in LIBRARY_KINDS and item.get("Name")]
                start += len(items)
                if len(items) < LIBRARY_PAGE or start >= page.get("TotalRecordCount", start):
                    break
        return titles

    def _health(self, ti: dict, item: dict) -> dict:
        return _transcode_health(ti, item)

    def _library(self, item_id: str, user_id: str) -> str | None:
        """The name of the library an item is in. A session does not say, so the item's parents
        are read (one GET, once per item). The viewer's id is needed: with it the answer holds
        the library as that person sees it ("TV Shows"), without it only the folders on disk."""
        if not user_id or not ITEM_ID.fullmatch(item_id):
            return None
        key = (str(self._http.base_url), item_id)
        if key in _libraries:
            return _libraries[key]
        try:
            parents = self._get(f"/Items/{item_id}/Ancestors", {"UserId": user_id})
        except httpx.HTTPStatusError:
            parents = []  # the server said no: remembered, so it is not asked on every read
        except (httpx.HTTPError, ValueError):
            return None  # could not ask: try again on the next read
        name = next((p.get("Name") for p in parents if isinstance(p, dict)
                     and p.get("Type") == "CollectionFolder" and p.get("Name")), None) \
            if isinstance(parents, list) else None
        if len(_libraries) >= LIBRARIES_KEPT:
            _libraries.clear()
        _libraries[key] = name
        return name

    def get_image(self, path: str) -> tuple[bytes, str]:
        if not POSTER_PATH.fullmatch(path):
            raise ValueError("unsupported image path")
        return self._get_image(path, {"maxHeight": 450, "quality": 85})

    def _normalise(self, s: dict) -> Session:
        item = s["NowPlayingItem"]
        play_state = s.get("PlayState", {})
        method: PlayMethod = {
            "DirectPlay": "direct_play",
            "DirectStream": "direct_stream",
            "Transcode": "transcode",
        }.get(play_state.get("PlayMethod"), "direct_play")
        runtime, position = item.get("RunTimeTicks"), play_state.get("PositionTicks")
        progress = round(position / runtime * 100, 1) if runtime and position is not None else None
        bitrate = (s.get("TranscodingInfo") or {}).get("Bitrate") or _source_bitrate(item)
        title = item.get("Name", "")
        if item.get("SeriesName"):
            title = f"{item['SeriesName']} - {title}"
        return Session(
            session_key=f"{s.get('Id', '')}:{item.get('Id', '')}",
            native_id=str(s.get("Id") or ""),
            library=self._library(str(item.get("Id") or ""), str(s.get("UserId") or "")),
            server=self.name,
            user=s.get("UserName", "Unknown"),
            title=title,
            episode=episode_label(item.get("ParentIndexNumber"), item.get("IndexNumber"))
            if item.get("Type") == "Episode" else None,
            media_type=str(item.get("Type", "unknown")).lower(),
            device=s.get("DeviceName") or "Unknown",
            platform=s.get("Client") or "Unknown",
            play_method=method,
            bandwidth_kbps=round(bitrate / 1000) if bitrate else None,
            progress_percent=progress,
            state="paused" if play_state.get("IsPaused") else "playing",
            poster=_poster(item),
            position_ms=position // TICKS_PER_MS if position is not None else None,
            duration_ms=runtime // TICKS_PER_MS if runtime else None,
            **self._health(s.get("TranscodingInfo") or {}, item),
            **self._details(s, item, play_state, method),
        )

    @staticmethod
    def _details(s: dict, item: dict, play_state: dict, method: PlayMethod) -> dict:
        ti = s.get("TranscodingInfo") or {}
        streams = item.get("MediaStreams") or []

        def stream_of(kind: str, index: int | None = None) -> dict | None:
            of_kind = [x for x in streams if x.get("Type") == kind]
            if index is not None:
                for x in of_kind:
                    if x.get("Index") == index:
                        return x
            return of_kind[0] if of_kind and kind != "Subtitle" else None

        def label(direct: bool | None) -> str:
            if method == "direct_play" or not ti:
                return "Direct Play"
            return "Direct Stream" if direct else "Transcode"

        video_stream = stream_of("Video") or {}
        video_label = label(ti.get("IsVideoDirect"))
        video = words((video_stream.get("Codec") or "").upper(),
                      resolution(video_stream.get("Height")))
        if video_label == "Transcode" and ti.get("VideoCodec"):
            video = f"{video} → {ti['VideoCodec'].upper()}"

        audio_stream = stream_of("Audio", play_state.get("AudioStreamIndex"))
        audio = ""
        if audio_stream:
            audio = f"{_language(audio_stream)} - " + words(
                (audio_stream.get("Codec") or "").upper(),
                channels(audio_stream.get("Channels")))
        sub_index = play_state.get("SubtitleStreamIndex")
        sub_stream = stream_of("Subtitle", sub_index) if sub_index not in (None, -1) else None
        subtitle = None
        if sub_stream:
            subtitle = with_label(
                "Direct Play" if method == "direct_play" else "Direct Stream",
                f"{_language(sub_stream)} - {(sub_stream.get('Codec') or '').upper()}"
                .rstrip(" -"),
            )

        container = (ti.get("Container") or (s["NowPlayingItem"].get("Container") or "")).upper()
        original = rate((_source_bitrate(item) or 0) / 1000)
        quality = (
            f"Converted ({rate(ti['Bitrate'] / 1000)})"
            if video_label == "Transcode" and ti.get("Bitrate")
            else f"Original ({original})" if original else "Original"
        )
        return {
            "product": s.get("Client"),
            "quality": quality,
            "container": with_label(label(ti.get("IsVideoDirect") and ti.get("IsAudioDirect")),
                                    container),
            "video": with_label(video_label, video),
            "audio": with_label(label(ti.get("IsAudioDirect")), audio),
            "subtitle": subtitle,
            "location": _location(s.get("RemoteEndPoint")),
        }
