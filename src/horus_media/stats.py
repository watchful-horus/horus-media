"""Aggregates play history into the datasets behind the graphs.

Days, hours and weekdays use the time zone from Settings (default: the host's own, so set TZ
in Docker); timestamps are stored in UTC.
"""

import sqlite3
from collections import Counter
from datetime import UTC, date, datetime, time, timedelta, tzinfo

WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
UNKNOWN = "Unknown"
METHODS = ["direct_play", "direct_stream", "transcode"]
HOURLY_MAX_DAYS = 90
HOUR = timedelta(hours=1)


def _local(ts: str, tz: tzinfo | None) -> datetime:
    return datetime.fromisoformat(ts).astimezone(tz)


def _bounds(start: date, end: date, tz: tzinfo | None) -> tuple[str, str]:
    """Inclusive local dates -> UTC ISO strings [lo, hi)."""
    lo = datetime.combine(start, time.min, tzinfo=tz).astimezone(UTC)
    hi = datetime.combine(end + timedelta(days=1), time.min, tzinfo=tz).astimezone(UTC)
    return lo.isoformat(), hi.isoformat()


def _ranked(counter: Counter) -> list[dict]:
    return [{"name": n, "count": c} for n, c in counter.most_common()]


def _bucket(extent: timedelta) -> timedelta:
    """Bandwidth bucket size from how much recorded data there is, so a few minutes of data
    still draws a line instead of collapsing into one hourly point."""
    if extent <= timedelta(hours=3):
        return timedelta(minutes=1)
    if extent <= timedelta(hours=24):
        return timedelta(minutes=5)
    if extent <= timedelta(days=3):
        return timedelta(minutes=15)
    if extent <= timedelta(days=14):
        return timedelta(hours=1)
    if extent <= timedelta(days=62):
        return timedelta(hours=3)
    return timedelta(days=1)


def _floor(dt: datetime, size: timedelta) -> datetime:
    if size >= timedelta(days=1):
        return dt.replace(hour=0, minute=0, second=0, microsecond=0)
    if size >= timedelta(hours=1):
        return dt.replace(minute=0, second=0, microsecond=0)
    minutes = size.seconds // 60
    return dt.replace(minute=dt.minute - dt.minute % minutes, second=0, microsecond=0)


def compute_stats(
    conn: sqlite3.Connection, start: date, end: date, tz: tzinfo | None = None,
    hourly: bool = False, only_user: str | None = None,
) -> dict:
    """`only_user` limits everything to one person's plays (and hides bandwidth, which is
    server-wide); used when normal users may only see their own activity."""
    lo, hi = _bounds(start, end, tz)
    servers = [dict(r) for r in conn.execute("SELECT id, name FROM servers ORDER BY id")]
    names = {s["id"]: s["name"] for s in servers}
    plays = conn.execute(
        "SELECT server_id, user, platform, play_method, media_type, started_at, last_seen_at, "
        "imported FROM history WHERE started_at >= ? AND started_at < ? "
        + ("AND user = ? COLLATE NOCASE " if only_user is not None else "")
        + "ORDER BY started_at",
        (lo, hi) if only_user is None else (lo, hi, only_user),
    ).fetchall()

    days = [(start + timedelta(days=i)) for i in range((end - start).days + 1)]
    per_day = {sid: Counter() for sid in names}
    by_user, by_platform, methods, types = Counter(), Counter(), Counter(), Counter()
    by_hour, by_weekday = [0] * 24, [0] * 7
    weekday_types: dict[str, list[int]] = {}
    per_day_method = {m: Counter() for m in METHODS}
    per_hour: dict[int, Counter] = {sid: Counter() for sid in names}
    per_hour_method = {m: Counter() for m in METHODS}
    # Seconds watched, counted where the play started (as the monthly chart does).
    watched_day = {sid: Counter() for sid in names}
    watched_hour: dict[int, Counter] = {sid: Counter() for sid in names}
    watched_total, imported = 0.0, 0
    for p in plays:
        local = _local(p["started_at"], tz)
        per_day[p["server_id"]][local.date()] += 1
        length = _length(p)
        if length is None:
            imported += 1
        else:
            watched_total += length
            watched_day[p["server_id"]][local.date()] += length
            if hourly:
                watched_hour[p["server_id"]][_floor(local, HOUR).isoformat()] += length
        by_user[p["user"] or UNKNOWN] += 1
        by_platform[p["platform"] or UNKNOWN] += 1
        methods[p["play_method"]] += 1
        if p["play_method"] in per_day_method:
            per_day_method[p["play_method"]][local.date()] += 1
        types[p["media_type"]] += 1
        by_hour[local.hour] += 1
        if hourly:
            key = _floor(local, HOUR).isoformat()
            per_hour[p["server_id"]][key] += 1
            if p["play_method"] in per_hour_method:
                per_hour_method[p["play_method"]][key] += 1
        by_weekday[local.weekday()] += 1
        weekday_types.setdefault(p["media_type"] or UNKNOWN, [0] * 7)[local.weekday()] += 1

    samples = conn.execute(
        "SELECT server_id, ts, kbps, COALESCE(peak_kbps, kbps) AS peak FROM bandwidth_samples "
        "WHERE ts >= ? AND ts < ? ORDER BY ts",
        (lo, hi),
    ).fetchall() if only_user is None else []
    extent = (
        _local(samples[-1]["ts"], tz) - _local(samples[0]["ts"], tz) if samples else timedelta(0)
    )
    size = _bucket(extent)
    # A sample is (average, peak). For a fresh sample the two are the same number; samples
    # older than a month have been thinned to one per five minutes and carry both.
    buckets: dict[tuple[int, datetime], list[tuple[int, int]]] = {}
    for r in samples:
        buckets.setdefault((r["server_id"], _floor(_local(r["ts"], tz), size)), []).append(
            (r["kbps"], r["peak"]))
    # Combined bandwidth: every server's sample from one poll shares a timestamp, so adding
    # them gives the true total at that moment (and a true peak, unlike summing peaks). For
    # thinned samples the servers' peaks are added, which can overstate the combined peak.
    per_poll: dict[str, tuple[int, int]] = {}
    for r in samples:
        kbps, peak = per_poll.get(r["ts"], (0, 0))
        per_poll[r["ts"]] = (kbps + r["kbps"], peak + r["peak"])
    total_buckets: dict[datetime, list[tuple[int, int]]] = {}
    for ts, pair in per_poll.items():
        total_buckets.setdefault(_floor(_local(ts, tz), size), []).append(pair)

    def point(bucket: datetime, pairs: list[tuple[int, int]]) -> list:
        return [bucket.isoformat(), round(sum(k for k, _ in pairs) / len(pairs)),
                max(p for _, p in pairs)]

    bandwidth_total = [point(b, v) for b, v in sorted(total_buckets.items())]
    bandwidth = []
    for sid, name in names.items():
        points = [
            point(b, v)
            for (s, b), v in sorted(buckets.items(), key=lambda kv: kv[0][1])
            if s == sid
        ]
        bandwidth.append({"server": name, "points": points})

    first = conn.execute("SELECT MIN(started_at) FROM history").fetchone()[0]
    first_sample = conn.execute("SELECT MIN(ts) FROM bandwidth_samples").fetchone()[0]
    bandwidth_since = _local(first_sample, tz).isoformat() if first_sample else None
    hourly_data: dict = {}
    if hourly:
        hours: list[str] = []
        seen: set[str] = set()
        t, stop = datetime.fromisoformat(lo), datetime.fromisoformat(hi)
        while t < stop:  # every local hour in the range (DST-safe: keys carry their offset)
            key = _floor(t.astimezone(tz), HOUR).isoformat()
            if key not in seen:
                seen.add(key)
                hours.append(key)
            t += HOUR
        hourly_data = {
            "plays_per_hour": {
                "hours": hours,
                "series": [{"server": names[sid], "data": [per_hour[sid][h] for h in hours]}
                           for sid in names],
                "watched": [{"server": names[sid],
                             "data": [round(watched_hour[sid][h] / 3600, 2) for h in hours]}
                            for sid in names],
            },
            "methods_per_hour": [{"name": m, "data": [per_hour_method[m][h] for h in hours]}
                                 for m in METHODS],
        }
    return {
        **hourly_data,
        "earliest": _local(first, tz).date().isoformat() if first else None,
        "methods_per_day": [
            {"name": m, "data": [per_day_method[m][d] for d in days]} for m in METHODS
        ],
        "range": {"start": start.isoformat(), "end": end.isoformat()},
        "total_plays": len(plays),
        # Hours watched in the range, and how many of the plays are imported ones without a length.
        "total_hours": round(watched_total / 3600, 1),
        "imported_plays": imported,
        "servers": servers,
        "plays_per_day": {
            "days": [d.isoformat() for d in days],
            "series": [
                {"server": names[sid], "data": [per_day[sid][d] for d in days]} for sid in names
            ],
            # Hours watched per day, per server, in the same order as `series`.
            "watched": [
                {"server": names[sid], "data": [round(watched_day[sid][d] / 3600, 2) for d in days]}
                for sid in names
            ],
        },
        "by_user": _ranked(by_user),
        "by_platform": _ranked(by_platform),
        "by_hour": by_hour,
        "by_weekday": {
            "labels": WEEKDAYS,
            "data": by_weekday,
            # The same plays split by media type, busiest type first, so the chart can stack them.
            "by_type": [
                {"name": name, "data": counts}
                for name, counts in sorted(weekday_types.items(), key=lambda kv: -sum(kv[1]))
            ],
        },
        "play_methods": _ranked(methods),
        "media_types": _ranked(types),
        "bandwidth": bandwidth,
        "bandwidth_total": bandwidth_total,
        # When the first bandwidth sample was ever recorded (imported history has none).
        "bandwidth_since": bandwidth_since,
    }


# One play counts for at most this long, so a player left on pause overnight (or a clock that
# jumped) cannot swamp a month.
LONGEST_PLAY_SECONDS = 12 * 3600


def _length(play: sqlite3.Row) -> float | None:
    """Seconds a play lasted, from its start to the last time it was seen (so a pause counts).
    An imported play has the length the server's own history gave it (Emby and Jellyfin); None
    when that history has no length (Plex), which is stored as an end equal to the start."""
    length = (datetime.fromisoformat(play["last_seen_at"])
              - datetime.fromisoformat(play["started_at"])).total_seconds()
    if play["imported"] and length <= 0:
        return None
    return min(max(length, 0.0), LONGEST_PLAY_SECONDS)


def compute_monthly(
    conn: sqlite3.Connection, tz: tzinfo | None = None, only_user: str | None = None,
    today: date | None = None, months: int = 12,
) -> dict:
    """Plays and hours watched per calendar month for the last `months` months, this month
    included, per server. Independent of the date range chosen on the Graphs page.

    Hours run from the start of a play to the last time it was seen, so a pause counts. A play
    imported from the server's own history counts the length that history gave it; one without
    a length (Plex) adds no hours, and `imported` says how many of the plays those are, so the
    page can explain a low month."""
    today = today or datetime.now(tz).date()
    year, month = today.year, today.month - (months - 1)
    while month < 1:
        year, month = year - 1, month + 12
    first = date(year, month, 1)
    keys = []
    for i in range(months):
        m = month - 1 + i
        keys.append(date(year + m // 12, m % 12 + 1, 1).isoformat())
    lo, hi = _bounds(first, today, tz)
    servers = [dict(r) for r in conn.execute("SELECT id, name FROM servers ORDER BY id")]
    counts = {s["id"]: Counter() for s in servers}
    seconds = {s["id"]: Counter() for s in servers}
    imported = 0
    rows = conn.execute(
        "SELECT server_id, started_at, last_seen_at, imported FROM history "
        "WHERE started_at >= ? AND started_at < ? "
        + ("AND user = ? COLLATE NOCASE" if only_user is not None else ""),
        (lo, hi) if only_user is None else (lo, hi, only_user),
    ).fetchall()
    for r in rows:
        if r["server_id"] not in counts:
            continue
        key = _local(r["started_at"], tz).date().replace(day=1).isoformat()
        counts[r["server_id"]][key] += 1
        length = _length(r)
        if length is None:
            imported += 1
            continue
        seconds[r["server_id"]][key] += length
    return {
        "months": keys,
        "series": [{"server": s["name"], "data": [counts[s["id"]][k] for k in keys]}
                   for s in servers],
        "hours": [{"server": s["name"],
                   "data": [round(seconds[s["id"]][k] / 3600, 1) for k in keys]}
                  for s in servers],
        "total": len(rows),
        "imported": imported,
    }


TOP = 10  # rows in each ranked list
SECOND = timedelta(seconds=1)


def _show(title: str) -> str:
    """The show an episode belongs to. The clients store an episode as "Show - Episode"."""
    return title.split(" - ", 1)[0] or title


def _top(counts: Counter, viewers: dict[str, set], popular: bool) -> list[dict]:
    """The ten busiest names. `popular` ranks by how many different people played it (and puts
    that number in `count`), with plays settling a tie; otherwise by plays."""
    def people(name: str) -> int:
        return len(viewers[name])
    if popular:
        order = sorted(counts, key=lambda n: (-people(n), -counts[n], n.casefold()))
    else:
        order = sorted(counts, key=lambda n: (-counts[n], -people(n), n.casefold()))
    return [{"name": n, "count": people(n) if popular else counts[n]} for n in order[:TOP]]


def _concurrent(rows: list[sqlite3.Row], lo: str, tz: tzinfo | None) -> dict:
    """The most streams playing at the same moment, in total and for each play method, with
    when that was first reached. A play runs from its start to the last time it was seen.
    Plays seen by the same poll share a timestamp and count as together; an imported play
    stops a second early, so two episodes played back to back are not counted as two at once.
    A play is counted under the method it ended on."""
    floor = datetime.fromisoformat(lo)
    events: list[tuple[datetime, int, str, int]] = []
    for r in rows:
        length = _length(r)
        if length is None:  # imported without a length: nothing to place on the clock
            continue
        begin = datetime.fromisoformat(r["started_at"])
        finish = begin + timedelta(seconds=length)
        if r["imported"]:
            finish = max(begin, finish - SECOND)
        if finish < floor:
            continue
        begin = max(begin, floor)
        events.append((begin, 0, r["play_method"], 1))
        events.append((finish, 1, r["play_method"], -1))
    now: Counter = Counter()
    best = {key: {"count": 0, "at": None} for key in ("streams", *METHODS)}
    for at, _, method, change in sorted(events):
        for key in ("streams", method):
            if key not in best:
                continue
            now[key] += change
            if now[key] > best[key]["count"]:
                best[key] = {"count": now[key], "at": at.astimezone(tz).isoformat()}
    return best


def compute_watch(
    conn: sqlite3.Connection, start: date, end: date, tz: tzinfo | None = None,
    only_user: str | None = None,
) -> dict:
    """Ranked lists for the Activity page: plays per person, most watched (plays) and most popular (different
    people) films and shows, the latest plays, plays per library, and the most streams at once.

    `only_user` limits it to one person's plays; the popular lists are then left empty, since
    they would only ever say one."""
    lo, hi = _bounds(start, end, tz)
    who = "AND user = ? COLLATE NOCASE " if only_user is not None else ""
    extra = () if only_user is None else (only_user,)
    plays = conn.execute(
        "SELECT h.user, h.title, h.media_type, h.library, h.started_at, s.name AS server "
        "FROM history h JOIN servers s ON s.id = h.server_id "
        "WHERE h.started_at >= ? AND h.started_at < ? " + who.replace("user", "h.user")
        + "ORDER BY h.started_at DESC, h.id DESC",
        (lo, hi, *extra),
    ).fetchall()
    counts = {"movie": Counter(), "episode": Counter()}
    viewers: dict[str, dict[str, set]] = {"movie": {}, "episode": {}}
    libraries: Counter = Counter()
    without_library = 0
    users: Counter = Counter()
    shown: dict[str, str] = {}  # one spelling per person, whatever the capitals
    for p in plays:
        person = p["user"] or UNKNOWN
        users[shown.setdefault(person.casefold(), person)] += 1
        kind = (p["media_type"] or "").lower()
        if kind in counts:
            name = p["title"] if kind == "movie" else _show(p["title"])
            counts[kind][name] += 1
            viewers[kind].setdefault(name, set()).add((p["user"] or UNKNOWN).casefold())
        if p["library"]:
            libraries[p["library"]] += 1
        else:
            without_library += 1

    def lists(kind: str) -> dict:
        return {
            "watched": _top(counts[kind], viewers[kind], popular=False),
            "popular": [] if only_user is not None
            else _top(counts[kind], viewers[kind], popular=True),
        }

    # Everything that was playing at some point in the range, including a play that began
    # before it (none lasts longer than LONGEST_PLAY_SECONDS).
    early = (datetime.fromisoformat(lo) - timedelta(seconds=LONGEST_PLAY_SECONDS)).isoformat()
    running = conn.execute(
        "SELECT play_method, started_at, last_seen_at, imported FROM history "
        "WHERE started_at >= ? AND started_at < ? " + who,
        (early, hi, *extra),
    ).fetchall()
    return {
        "range": {"start": start.isoformat(), "end": end.isoformat()},
        "total_plays": len(plays),
        "users": _ranked(users)[:TOP],
        "movies": lists("movie"),
        "shows": lists("episode"),
        "recent": [
            {"title": p["title"], "user": p["user"] or UNKNOWN, "server": p["server"],
             "started_at": _local(p["started_at"], tz).isoformat()}
            for p in plays[:TOP]
        ],
        "libraries": _ranked(libraries)[:TOP],
        # Plays whose library is not known: recorded before 0.4.26, imported, or from a server
        # that does not name the library with the session.
        "without_library": without_library,
        "concurrent": _concurrent(running, lo, tz),
    }
