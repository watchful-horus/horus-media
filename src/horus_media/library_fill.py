"""Fills in the library of plays recorded without one (before Horus kept it, or imported).

A play only has its title, so the server's libraries are listed (films and shows, read-only)
and each title is looked up in that list. A play gets a library only when exactly one library
has its title; anything else is left as it is.
"""

import logging
import sqlite3
from collections import Counter

import httpx

from .clients import make_client
from .store import ServerStore

log = logging.getLogger(__name__)
SEPARATOR = " - "  # the clients store an episode as "Show - Episode"


class LibraryFillError(Exception):
    """The libraries could not be read. The message is safe to show."""


def _key(title: str) -> str:
    return " ".join(title.split()).casefold()


def _shows(title: str) -> list[str]:
    """Every show an episode's stored title could belong to: the text before each " - ". A show
    or an episode may have " - " in its own name, so there can be more than one."""
    parts = title.split(SEPARATOR)
    return [SEPARATOR.join(parts[:n]) for n in range(1, len(parts))] or [title]


def match(rows: list[sqlite3.Row], titles: list[tuple[str, str, str]]) -> tuple[dict[int, str], dict]:
    """Which library each play belongs to, by id, and how the rest fell out. `titles` is
    (library, "movie" or "show", title) for everything the server has."""
    found: dict[str, dict[str, set[str]]] = {"movie": {}, "show": {}}
    for library, kind, title in titles:
        if kind in found and library and title:
            found[kind].setdefault(_key(title), set()).add(library)
    chosen: dict[int, str] = {}
    counts = {"several": 0, "not_found": 0, "other": 0}
    for r in rows:
        kind = (r["media_type"] or "").lower()
        if kind == "movie":
            libraries = found["movie"].get(_key(r["title"]), set())
        elif kind == "episode":
            libraries = set().union(*(found["show"].get(_key(s), set()) for s in _shows(r["title"])))
        else:
            counts["other"] += 1
            continue
        if len(libraries) == 1:
            chosen[r["id"]] = next(iter(libraries))
        else:
            counts["several" if libraries else "not_found"] += 1
    return chosen, counts


def fill_libraries(store: ServerStore, server_id: int,
                   transport: httpx.BaseTransport | None = None, dry_run: bool = False) -> dict:
    """Give this server's plays that have no library the one their title is found in. Safe to
    repeat: a play that already has a library is never touched. `dry_run` only counts."""
    found = store.get_with_token(server_id)
    if found is None:
        raise KeyError(server_id)
    row, token = found
    client = make_client(row["type"], row["name"], row["url"], token, transport=transport)
    try:
        titles = client.library_titles()
    except NotImplementedError:
        raise LibraryFillError("This server type can't list its libraries") from None
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as e:
        log.warning("library fill failed for %s: %s", row["name"], type(e).__name__)
        raise LibraryFillError("Could not read the libraries from that server") from None
    finally:
        client.close()
    conn = store.conn
    rows = conn.execute(
        "SELECT id, title, media_type FROM history WHERE server_id = ? AND library = ''",
        (server_id,),
    ).fetchall()
    chosen, counts = match(rows, titles)
    if not dry_run:
        with conn:
            conn.executemany(
                "UPDATE history SET library = ? WHERE id = ? AND library = ''",
                [(library, id_) for id_, library in chosen.items()],
            )
    per_library = Counter(chosen.values())
    log.info("library fill for server %d%s: %d plays without a library, %d filled, %d in several "
             "libraries, %d not found, %d neither film nor episode",
             server_id, " (dry run)" if dry_run else "", len(rows), len(chosen),
             counts["several"], counts["not_found"], counts["other"])
    return {
        "checked": len(rows), "filled": len(chosen), **counts,
        "libraries": [{"name": n, "count": c} for n, c in per_library.most_common()],
        "titles_read": len(titles),
    }
