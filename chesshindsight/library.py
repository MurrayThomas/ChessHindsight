"""The reference library: games by titled players, kept for comparison.

Why a local corpus rather than an online opening explorer: Lichess's explorer
(explorer.lichess.ovh) has been unavailable to third parties since an
infrastructure incident in February 2026 and answers 401 to everything, so
anything built on it would not work. Downloading the players you actually care
about is also a better fit for an app that already indexes positions locally —
the same tree query answers "what did I play here" and "what did Carlsen play
here", and it keeps working offline.

The games live in the ordinary `games` table with `collection = 'titled'`, so
the position index, the filter model and the tree code all apply unchanged.
That column is what keeps them out of the user's own statistics.
"""

from __future__ import annotations

import datetime as dt
import sqlite3

from .config import Config
from .db import get_sync_state, set_sync_state
from .ingest import IngestStats, ingest
from .sources import chesscom, lichess

COLLECTION = "titled"

SOURCES = ("chesscom", "lichess")

# One player's games in the library, as ids: a UNION of a range of each colour
# index. Written as `white_lower = x OR black_lower = x`, SQLite walks every
# game in the library instead, which at a few hundred thousand reference games
# is seconds per question.
_PLAYER_GAME_IDS = f"""
    SELECT id FROM games
     WHERE collection = '{COLLECTION}' AND source = :source AND white_lower = :lower
    UNION
    SELECT id FROM games
     WHERE collection = '{COLLECTION}' AND source = :source AND black_lower = :lower"""


class LibraryError(RuntimeError):
    pass


def _profile(source: str, username: str, config: Config) -> dict:
    if source == "chesscom":
        return chesscom.profile(username)
    if source == "lichess":
        return lichess.profile(username, config.lichess_token)
    raise LibraryError(f"unknown source {source!r}")


def search(source: str, query: str, title: str = "GM", limit: int = 12,
           config: Config | None = None) -> list[dict]:
    """Find titled accounts to add, by username."""
    config = config or Config.load()
    if source == "chesscom":
        return chesscom.search_titled(query, title=title, limit=limit)
    if source == "lichess":
        return lichess.search_titled(query, limit=limit, token=config.lichess_token)
    raise LibraryError(f"unknown source {source!r}")


def add_player(
    conn: sqlite3.Connection,
    source: str,
    username: str,
    config: Config | None = None,
    require_title: bool = True,
) -> dict:
    """Put a player on the roster, verifying the account exists first.

    Verifying up front matters: a typo would otherwise sit in the roster and
    fail on every sync, and the title is needed anyway — Chess.com reports it on
    the profile rather than on each game.
    """
    config = config or Config.load()
    source = (source or "").strip().lower()
    username = (username or "").strip()
    if source not in SOURCES:
        raise LibraryError(f"Unknown source {source!r}")
    if not username:
        raise LibraryError("Enter a username")

    prof = _profile(source, username, config)
    if require_title and not prof.get("title"):
        raise LibraryError(
            f"{prof['username']} has no federation title on {source}. "
            f"The reference library is for titled players — add them anyway "
            f"by unticking 'titled players only'."
        )

    conn.execute(
        """INSERT INTO library_players
               (source, username, username_lower, title, real_name)
           VALUES (:source, :username, :lower, :title, :real_name)
           ON CONFLICT (source, username_lower) DO UPDATE SET
               username = excluded.username,
               title = excluded.title,
               real_name = excluded.real_name""",
        {
            "source": source,
            "username": prof["username"],
            "lower": prof["username"].lower(),
            "title": prof.get("title"),
            "real_name": prof.get("real_name"),
        },
    )
    conn.commit()
    return {**prof, "games": 0}


# Games deleted per statement while removing a player. Only sets how often
# progress is reported: the batches share one transaction, because committing
# between them rewrites the same index pages over and over and is several
# times slower in all.
_REMOVE_BATCH = 2000

# Page cache for the removal, in KiB. Each game's positions are scattered all
# over the position index, so the delete touches most of that index's pages;
# SQLite's default 2 MB cache evicts them between one game and the next and
# reads them back from disk again and again. Allocated only as pages are used,
# and released when the removal ends.
_REMOVE_CACHE_KIB = 256 * 1024


def remove_player(
    conn: sqlite3.Connection, source: str, username: str,
    delete_games: bool = True, progress=None,
) -> int:
    """Drop a player from the roster, and by default their games with them.

    Keeping the games would leave them in the explorer with no way to see where
    they came from, so removal deletes both unless asked otherwise. Only games
    in the reference library are touched — if the same person happens to be an
    opponent in the user's own games, those stay.
    """
    lower = (username or "").strip().lower()
    removed = 0
    if delete_games:
        ids = sorted(
            r[0] for r in conn.execute(
                _PLAYER_GAME_IDS, {"source": source, "lower": lower}
            )
        )
        cache_before = conn.execute("PRAGMA cache_size").fetchone()[0]
        conn.execute(f"PRAGMA cache_size = -{_REMOVE_CACHE_KIB}")
        try:
            for start in range(0, len(ids), _REMOVE_BATCH):
                batch = ids[start:start + _REMOVE_BATCH]
                cur = conn.execute(
                    f"DELETE FROM games WHERE id IN ({','.join('?' * len(batch))})",
                    batch,
                )
                removed += cur.rowcount or 0
                if progress:
                    progress(
                        f"Removing {username}: {start + len(batch):,} of "
                        f"{len(ids):,} games"
                    )
            # game_positions is ON DELETE CASCADE, but `positions` is shared
            # display metadata for every game that ever reached a square, so it
            # is left alone — an orphan row there is harmless and gets reused.
            _finish_removal(conn, source, lower)
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.execute(f"PRAGMA cache_size = {cache_before}")
        return removed

    _finish_removal(conn, source, lower)
    return removed


def _finish_removal(conn: sqlite3.Connection, source: str, lower: str) -> None:
    """Take the player off the roster and commit, games and all."""
    conn.execute(
        "DELETE FROM library_players WHERE source = ? AND username_lower = ?",
        (source, lower),
    )
    conn.execute(
        "DELETE FROM sync_state WHERE key = ?", (f"library:{source}:{lower}",)
    )
    conn.commit()


def list_players(conn: sqlite3.Connection) -> list[dict]:
    """The roster, with how many games of each are actually held.

    Counted as games-as-White plus games-as-Black rather than with one OR: each
    half is answered from its own index without touching a games row, while
    SQLite plans the OR as a walk over every game in the library. A game with
    the player on both sides is impossible, so the halves never overlap.
    """
    rows = conn.execute(
        f"""SELECT p.source, p.username, p.username_lower, p.title, p.real_name,
                   p.added_at, p.synced_at,
                   (SELECT COUNT(*) FROM games g
                     WHERE g.collection = '{COLLECTION}' AND g.source = p.source
                       AND g.white_lower = p.username_lower)
                 + (SELECT COUNT(*) FROM games g
                     WHERE g.collection = '{COLLECTION}' AND g.source = p.source
                       AND g.black_lower = p.username_lower) games
            FROM library_players p
            ORDER BY p.title IS NULL, p.title, p.username COLLATE NOCASE"""
    ).fetchall()
    return [dict(r) for r in rows]


def _last_played_ms(conn: sqlite3.Connection, source: str, lower: str) -> int | None:
    row = conn.execute(
        f"SELECT MAX(played_at) m FROM games WHERE id IN ({_PLAYER_GAME_IDS})",
        {"source": source, "lower": lower},
    ).fetchone()
    if not row or not row["m"]:
        return None
    try:
        stamp = dt.datetime.fromisoformat(row["m"])
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=dt.timezone.utc)
    return int(stamp.timestamp() * 1000)


def sync_player(
    conn: sqlite3.Connection,
    config: Config,
    source: str,
    username: str,
    progress=None,
    full: bool = False,
) -> IngestStats:
    """Download a roster player's games into the reference library."""
    lower = username.lower()
    row = conn.execute(
        "SELECT title FROM library_players WHERE source = ? AND username_lower = ?",
        (source, lower),
    ).fetchone()
    titles = {lower: row["title"]} if row and row["title"] else {}
    state_key = f"library:{source}:{lower}"

    if source == "chesscom":
        cursor = None if full else get_sync_state(conn, state_key)
        games = chesscom.fetch_games(username, since_archive=cursor, progress=progress)
        stats = ingest(
            conn, games, config, progress=progress,
            collection=COLLECTION, titles=titles,
        )
        latest = chesscom.latest_archive(username)
        if latest:
            set_sync_state(conn, state_key, latest)

    elif source == "lichess":
        since_ms = None
        if not full:
            since_ms = _last_played_ms(conn, "lichess", lower)
            if since_ms:
                since_ms += 1
        games = lichess.fetch_games(
            username, since_ms=since_ms, token=config.lichess_token, progress=progress
        )
        stats = ingest(
            conn, games, config, progress=progress,
            collection=COLLECTION, titles=titles,
        )
        set_sync_state(conn, state_key, dt.datetime.now(dt.timezone.utc).isoformat())

    else:
        raise LibraryError(f"unknown source {source!r}")

    conn.execute(
        "UPDATE library_players SET synced_at = datetime('now') "
        "WHERE source = ? AND username_lower = ?",
        (source, lower),
    )
    conn.commit()
    return stats


def sync_all(
    conn: sqlite3.Connection, config: Config, progress=None, full: bool = False
) -> dict[str, IngestStats]:
    """Refresh every player on the roster, carrying on past a failure."""
    results: dict[str, IngestStats] = {}
    for player in list_players(conn):
        key = f"{player['source']}:{player['username']}"
        if progress:
            progress(f"Library: {key}…")
        try:
            results[key] = sync_player(
                conn, config, player["source"], player["username"],
                progress=progress, full=full,
            )
        except Exception as exc:  # one unreachable account must not stop the rest
            if progress:
                progress(f"ERROR {key}: {exc}")
            results[key] = exc  # type: ignore[assignment]
    return results


def summary(conn: sqlite3.Connection) -> dict:
    """Headline numbers for the library, for the Explorer's empty state."""
    row = conn.execute(
        "SELECT COUNT(*) games, MIN(played_at) first, MAX(played_at) last "
        "FROM games WHERE collection = ?",
        (COLLECTION,),
    ).fetchone()
    players = conn.execute("SELECT COUNT(*) c FROM library_players").fetchone()["c"]
    return {
        "games": row["games"] or 0,
        "players": players,
        "first_game": row["first"],
        "last_game": row["last"],
    }
