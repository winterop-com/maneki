"""`library.db`: the movie and series library index in the server data dir.

One SQLite file holds folders, items (movie / series / season / episode),
sources (physical files), their links, credits, per-user progress and an FTS5
index. It is the only state the library page reads, so listing a page never
touches a media volume.

The file also holds what cannot be rebuilt from disk: watch progress and
manual matches. It is therefore never deleted; schema changes go through
`MIGRATIONS`, one step per version, applied in place on open.

Concurrency follows `video/serve/scan_cache.py`: one connection opened with
`check_same_thread=False` in autocommit mode, WAL so another process (the
`maneki library scan` CLI next to a running server) can read while one writes,
and, like `progress.py`, an `RLock` that serialises this process's threads on
the connection. Writes run in `BEGIN IMMEDIATE` transactions; a method that
calls another inside its transaction joins it.

Every method that changes a source's state or an item's links recomputes the
`connected` rollup of the items it touched, so `connected` is never stale.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from pathlib import Path
from threading import RLock
from typing import Any, Final, Literal

from maneki.video.library.config import library_db_path
from maneki.video.library.models import (
    Credit,
    EpisodeRow,
    FolderCounts,
    FolderType,
    Item,
    ItemCardRow,
    ItemDetailData,
    ItemKind,
    ItemPage,
    ItemProgress,
    ItemUpdate,
    LibraryFolder,
    MatchState,
    SearchResults,
    SeasonRow,
    Source,
    SourceProbe,
    SourceState,
    rank_sources,
    sort_title_for,
)
from maneki.video.serve.progress import FINISHED_TAIL_RATIO, FINISHED_TAIL_S

log = logging.getLogger(__name__)

SortKey = Literal["title", "year", "added"]
SortOrder = Literal["asc", "desc"]

# Current schema version. Opening an older file runs `MIGRATIONS[v]` for each
# v from the stored version up to this one; a newer file is refused.
SCHEMA_VERSION: Final[int] = 2


def _v1_metadata_bookkeeping(conn: sqlite3.Connection) -> None:
    """v1 -> v2: when a provider lookup last found nothing for an item, and when its local art was looked for.

    `metadata.enrich_pending` uses them so a title that never matches is not
    searched on every run and keyless runs do not re-list every media folder.
    """
    conn.execute("ALTER TABLE item ADD COLUMN metadata_attempted_at REAL")
    conn.execute("ALTER TABLE item ADD COLUMN art_checked_at REAL")


# `MIGRATIONS[v]` upgrades a version-v file to v + 1 inside the open transaction.
# A schema bump adds a step here and raises SCHEMA_VERSION; the base schema
# below stays at version 1 so fresh files run the same steps as old ones.
MIGRATIONS: dict[int, Callable[[sqlite3.Connection], None]] = {1: _v1_metadata_bookkeeping}

# Same tuning as the video scan cache, plus the foreign keys the cascades rely
# on and a busy timeout for a CLI scan writing beside a running server.
_PRAGMAS: Final[tuple[str, ...]] = (
    "journal_mode = WAL",
    "synchronous = NORMAL",
    "temp_store = MEMORY",
    "mmap_size = 67108864",  # 64 MiB
    "foreign_keys = ON",
    "busy_timeout = 5000",
)

_META_TABLE: Final[str] = "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"

# Version 1. Never edit in place once released: add a migration step instead.
_BASE_SCHEMA: Final[tuple[str, ...]] = (
    """
    CREATE TABLE folder (
        id             INTEGER PRIMARY KEY,
        path           TEXT NOT NULL UNIQUE,
        type           TEXT NOT NULL CHECK (type IN ('movies', 'series')),
        online         INTEGER NOT NULL DEFAULT 0,
        last_scan_at   REAL,
        last_online_at REAL
    )
    """,
    """
    CREATE TABLE item (
        id             INTEGER PRIMARY KEY,
        kind           TEXT NOT NULL CHECK (kind IN ('movie', 'series', 'season', 'episode')),
        parent_id      INTEGER REFERENCES item(id) ON DELETE CASCADE,
        title          TEXT NOT NULL,
        sort_title     TEXT NOT NULL,
        original_title TEXT,
        year           INTEGER,
        overview       TEXT,
        tmdb_id        INTEGER,
        tvdb_id        INTEGER,
        imdb_id        TEXT,
        season_no      INTEGER,
        episode_no     INTEGER,
        air_date       TEXT,
        runtime_s      INTEGER,
        genres         TEXT NOT NULL DEFAULT '[]',
        rating         REAL,
        poster         TEXT,
        backdrop       TEXT,
        still          TEXT,
        match_state    TEXT NOT NULL DEFAULT 'unmatched'
                       CHECK (match_state IN ('unmatched', 'matched', 'nfo', 'manual')),
        fallback_key   TEXT,
        connected      INTEGER NOT NULL DEFAULT 0,
        added_at       REAL NOT NULL,
        updated_at     REAL NOT NULL,
        metadata_at    REAL
    )
    """,
    "CREATE UNIQUE INDEX item_movie_tmdb ON item(tmdb_id) WHERE kind = 'movie' AND tmdb_id IS NOT NULL",
    "CREATE UNIQUE INDEX item_series_tvdb ON item(tvdb_id) WHERE kind = 'series' AND tvdb_id IS NOT NULL",
    "CREATE UNIQUE INDEX item_season_no ON item(parent_id, season_no) WHERE kind = 'season'",
    "CREATE UNIQUE INDEX item_episode_no ON item(parent_id, season_no, episode_no) WHERE kind = 'episode'",
    # Unmatched files group by fallback key; one item per key and kind, so a
    # lookup by key is never ambiguous (a matched item keeps its key for regrouping).
    "CREATE UNIQUE INDEX item_fallback ON item(kind, fallback_key) WHERE fallback_key IS NOT NULL",
    "CREATE INDEX item_parent ON item(parent_id)",
    "CREATE INDEX item_kind_title ON item(kind, sort_title)",
    "CREATE INDEX item_kind_year ON item(kind, year)",
    "CREATE INDEX item_kind_added ON item(kind, added_at)",
    """
    CREATE TABLE source (
        id            INTEGER PRIMARY KEY,
        folder_id     INTEGER NOT NULL REFERENCES folder(id) ON DELETE CASCADE,
        rel_path      TEXT NOT NULL,
        size          INTEGER NOT NULL,
        mtime         REAL NOT NULL,
        fingerprint   TEXT NOT NULL,
        state         TEXT NOT NULL DEFAULT 'connected' CHECK (state IN ('connected', 'missing', 'offline')),
        duration_s    REAL,
        width         INTEGER,
        height        INTEGER,
        video_codec   TEXT,
        audio_codecs  TEXT NOT NULL DEFAULT '[]',
        bitrate       INTEGER,
        subtitles     TEXT NOT NULL DEFAULT '[]',
        first_seen_at REAL NOT NULL,
        last_seen_at  REAL NOT NULL,
        missing_since REAL,
        UNIQUE (folder_id, rel_path)
    )
    """,
    "CREATE INDEX source_fingerprint ON source(fingerprint)",
    """
    CREATE TABLE item_source (
        item_id   INTEGER NOT NULL REFERENCES item(id) ON DELETE CASCADE,
        source_id INTEGER NOT NULL REFERENCES source(id) ON DELETE CASCADE,
        PRIMARY KEY (item_id, source_id)
    ) WITHOUT ROWID
    """,
    "CREATE INDEX item_source_source ON item_source(source_id, item_id)",
    """
    CREATE TABLE credit (
        id        INTEGER PRIMARY KEY,
        item_id   INTEGER NOT NULL REFERENCES item(id) ON DELETE CASCADE,
        person    TEXT NOT NULL,
        role      TEXT NOT NULL CHECK (role IN ('cast', 'director', 'writer')),
        character TEXT,
        ord       INTEGER NOT NULL DEFAULT 0,
        profile   TEXT
    )
    """,
    "CREATE INDEX credit_item ON credit(item_id, ord)",
    """
    CREATE TABLE user_progress (
        user           TEXT NOT NULL,
        item_id        INTEGER NOT NULL REFERENCES item(id) ON DELETE CASCADE,
        position_s     REAL NOT NULL,
        duration_s     REAL,
        finished       INTEGER NOT NULL DEFAULT 0,
        last_source_id INTEGER REFERENCES source(id) ON DELETE SET NULL,
        updated_at     REAL NOT NULL,
        PRIMARY KEY (user, item_id)
    )
    """,
    "CREATE INDEX user_progress_recent ON user_progress(user, updated_at)",
    "CREATE INDEX user_progress_item ON user_progress(item_id)",
    """
    CREATE VIRTUAL TABLE item_fts USING fts5(
        title, original_title, overview, "cast", tokenize = 'unicode61 remove_diacritics 2'
    )
    """,
    # Fires for cascaded deletes too (a series takes its seasons and episodes along).
    "CREATE TRIGGER item_fts_delete AFTER DELETE ON item BEGIN DELETE FROM item_fts WHERE rowid = old.id; END",
)

_SCHEMA_VERSION_KEY: Final[str] = "schema_version"

# Progress columns of `user_progress p`, aliased so they never shadow `item i` columns.
_PROGRESS_COLS: Final[str] = (
    "p.user AS p_user, p.item_id AS p_item_id, p.position_s AS p_position_s, p.duration_s AS p_duration_s, "
    "p.finished AS p_finished, p.last_source_id AS p_last_source_id, p.updated_at AS p_updated_at"
)

# Episode -> season -> series columns for `EpisodeRow`, given `se` (season) and `sr` (series) joins.
_EPISODE_REF_COLS: Final[str] = "se.id AS ref_season_id, sr.id AS ref_series_id, sr.title AS ref_series_title"

# Episode counts of a series `i`; `:user` is the reader (NULL counts nothing as watched).
_SERIES_COUNT_COLS: Final[str] = """
    CASE WHEN i.kind = 'series' THEN (
        SELECT COUNT(*) FROM item se JOIN item e ON e.parent_id = se.id
        WHERE se.parent_id = i.id AND se.kind = 'season' AND e.kind = 'episode'
    ) END AS c_episodes,
    CASE WHEN i.kind = 'series' THEN (
        SELECT COUNT(*) FROM item se JOIN item e ON e.parent_id = se.id
        JOIN user_progress up ON up.item_id = e.id AND up.user = :user AND up.finished = 1
        WHERE se.parent_id = i.id AND se.kind = 'season' AND e.kind = 'episode'
    ) END AS c_watched
"""

_ORDER_SQL: Final[dict[tuple[str, str], str]] = {
    ("title", "asc"): "i.sort_title ASC, i.id ASC",
    ("title", "desc"): "i.sort_title DESC, i.id DESC",
    ("year", "asc"): "i.year IS NULL, i.year ASC, i.sort_title ASC, i.id ASC",
    ("year", "desc"): "i.year IS NULL, i.year DESC, i.sort_title ASC, i.id ASC",
    ("added", "asc"): "i.added_at ASC, i.id ASC",
    ("added", "desc"): "i.added_at DESC, i.id DESC",
}

_ITEM_UPDATE_COLUMNS: Final[frozenset[str]] = frozenset(ItemUpdate.model_fields)


class LibraryDBError(RuntimeError):
    """`library.db` cannot be used: a newer schema, or a request that breaks its rules."""


def _now(now: float | None) -> float:
    return time.time() if now is None else now


def _ids_json(ids: Iterable[int]) -> str:
    """Item ids as one JSON array parameter, read with `json_each(?)` (no variable limit)."""
    return json.dumps(sorted(set(ids)))


def _item(row: sqlite3.Row) -> Item:
    return Item(
        id=row["id"],
        kind=ItemKind(row["kind"]),
        parent_id=row["parent_id"],
        title=row["title"],
        sort_title=row["sort_title"],
        original_title=row["original_title"],
        year=row["year"],
        overview=row["overview"],
        tmdb_id=row["tmdb_id"],
        tvdb_id=row["tvdb_id"],
        imdb_id=row["imdb_id"],
        season_no=row["season_no"],
        episode_no=row["episode_no"],
        air_date=row["air_date"],
        runtime_s=row["runtime_s"],
        genres=json.loads(row["genres"]),
        rating=row["rating"],
        poster=row["poster"],
        backdrop=row["backdrop"],
        still=row["still"],
        match_state=MatchState(row["match_state"]),
        fallback_key=row["fallback_key"],
        connected=bool(row["connected"]),
        added_at=row["added_at"],
        updated_at=row["updated_at"],
        metadata_at=row["metadata_at"],
    )


def _source(row: sqlite3.Row) -> Source:
    return Source(
        id=row["id"],
        folder_id=row["folder_id"],
        rel_path=row["rel_path"],
        size=row["size"],
        mtime=row["mtime"],
        fingerprint=row["fingerprint"],
        state=SourceState(row["state"]),
        duration_s=row["duration_s"],
        width=row["width"],
        height=row["height"],
        video_codec=row["video_codec"],
        audio_codecs=json.loads(row["audio_codecs"]),
        bitrate=row["bitrate"],
        subtitles=json.loads(row["subtitles"]),
        first_seen_at=row["first_seen_at"],
        last_seen_at=row["last_seen_at"],
        missing_since=row["missing_since"],
    )


def _folder(row: sqlite3.Row) -> LibraryFolder:
    return LibraryFolder(
        id=row["id"],
        path=row["path"],
        type=FolderType(row["type"]),
        online=bool(row["online"]),
        last_scan_at=row["last_scan_at"],
        last_online_at=row["last_online_at"],
    )


def _progress(row: sqlite3.Row, prefix: str = "") -> ItemProgress | None:
    if row[f"{prefix}user"] is None:
        return None
    return ItemProgress(
        user=row[f"{prefix}user"],
        item_id=row[f"{prefix}item_id"],
        position_s=row[f"{prefix}position_s"],
        duration_s=row[f"{prefix}duration_s"],
        finished=bool(row[f"{prefix}finished"]),
        last_source_id=row[f"{prefix}last_source_id"],
        updated_at=row[f"{prefix}updated_at"],
    )


def _card(row: sqlite3.Row) -> ItemCardRow:
    item = _item(row)
    if item.kind is ItemKind.SERIES:
        episodes = int(row["c_episodes"] or 0)
        return ItemCardRow(item=item, episode_count=episodes, unwatched_count=episodes - int(row["c_watched"] or 0))
    return ItemCardRow(item=item, progress=_progress(row, "p_"))


def _episode(row: sqlite3.Row) -> EpisodeRow:
    return EpisodeRow(
        item=_item(row),
        series_id=row["ref_series_id"],
        series_title=row["ref_series_title"],
        season_id=row["ref_season_id"],
        progress=_progress(row, "p_"),
    )


def _fts_query(text: str) -> str:
    """Prefix-match every word of a free-text query; FTS5 syntax in the input is neutralised."""
    words = [w for w in "".join(c if c.isalnum() else " " for c in text).split() if w]
    return " ".join(f'"{w}"*' for w in words)


class LibraryDB:
    """Repository over `library.db`. Open once per process and share it between threads."""

    def __init__(self, path: Path) -> None:
        """Open (creating or migrating as needed) the library DB at `path`."""
        self.path = path
        self._lock = RLock()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        for pragma in _PRAGMAS:
            self._conn.execute(f"PRAGMA {pragma}")
        self._migrate()

    @classmethod
    def open(cls, path: Path | None = None) -> LibraryDB:
        """Open the DB at `path`, default `<data_dir>/library.db` from the settings."""
        return cls(path or library_db_path())

    def close(self) -> None:
        """Close the connection."""
        with self._lock:
            self._conn.close()

    def __enter__(self) -> LibraryDB:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- plumbing -------------------------------------------------------------

    @contextmanager
    def transaction(self) -> Generator[sqlite3.Connection]:
        """A write transaction (`BEGIN IMMEDIATE`); joins the caller's when one is already open on this thread.

        Callers batch many repository writes into one commit with it; only the
        outermost block commits, and an exception out of it rolls everything back.
        """
        with self._lock:
            if self._conn.in_transaction:
                yield self._conn
                return
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    @contextmanager
    def savepoint(self, name: str = "sp") -> Generator[None]:
        """A savepoint inside the current (or a new) transaction: an exception rolls back only this block."""
        with self.transaction() as conn:
            conn.execute(f"SAVEPOINT {name}")
            try:
                yield
            except BaseException:
                conn.execute(f"ROLLBACK TO {name}")
                conn.execute(f"RELEASE {name}")
                raise
            conn.execute(f"RELEASE {name}")

    @contextmanager
    def _read(self) -> Generator[sqlite3.Connection]:
        with self._lock:
            yield self._conn

    def _migrate(self) -> None:
        with self.transaction() as conn:
            conn.execute(_META_TABLE)
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (_SCHEMA_VERSION_KEY,)).fetchone()
            if row is None:
                for statement in _BASE_SCHEMA:
                    conn.execute(statement)
                version = 1
                self._set_meta(conn, _SCHEMA_VERSION_KEY, "1")
            else:
                version = int(row["value"])
            if version > SCHEMA_VERSION:
                raise LibraryDBError(
                    f"{self.path} has library schema v{version}, newer than this maneki (v{SCHEMA_VERSION})"
                )
            while version < SCHEMA_VERSION:
                log.info("library db: migrating %s from schema v%d to v%d", self.path, version, version + 1)
                MIGRATIONS[version](conn)
                version += 1
                self._set_meta(conn, _SCHEMA_VERSION_KEY, str(version))

    @staticmethod
    def _set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    # -- meta -----------------------------------------------------------------

    @property
    def schema_version(self) -> int:
        """The schema version stored in the file."""
        value = self.get_meta(_SCHEMA_VERSION_KEY)
        return int(value) if value is not None else 0

    def get_meta(self, key: str) -> str | None:
        """A `meta` value (scan bookkeeping), or None."""
        with self._read() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        """Store a `meta` value."""
        with self.transaction() as conn:
            self._set_meta(conn, key, value)

    # -- folders --------------------------------------------------------------

    def upsert_folder(self, path: str | Path, type: FolderType) -> LibraryFolder:
        """Add a folder, or change the type of the folder already at `path`."""
        with self.transaction() as conn:
            row = conn.execute(
                "INSERT INTO folder(path, type) VALUES (?, ?) "
                "ON CONFLICT(path) DO UPDATE SET type = excluded.type RETURNING *",
                (str(path), type.value),
            ).fetchone()
        return _folder(row)

    def get_folder(self, folder_id: int) -> LibraryFolder | None:
        """The folder with this id, or None."""
        with self._read() as conn:
            row = conn.execute("SELECT * FROM folder WHERE id = ?", (folder_id,)).fetchone()
        return _folder(row) if row else None

    def get_folder_by_path(self, path: str | Path) -> LibraryFolder | None:
        """The folder at this path, or None."""
        with self._read() as conn:
            row = conn.execute("SELECT * FROM folder WHERE path = ?", (str(path),)).fetchone()
        return _folder(row) if row else None

    def list_folders(self) -> list[LibraryFolder]:
        """Every folder, by path."""
        with self._read() as conn:
            rows = conn.execute("SELECT * FROM folder ORDER BY path").fetchall()
        return [_folder(r) for r in rows]

    def set_folder_online(self, folder_id: int, online: bool, *, now: float | None = None) -> None:
        """Flip the folder's online flag (stamping `last_online_at` when online); sources are untouched."""
        with self.transaction() as conn:
            if online:
                conn.execute("UPDATE folder SET online = 1, last_online_at = ? WHERE id = ?", (_now(now), folder_id))
            else:
                conn.execute("UPDATE folder SET online = 0 WHERE id = ?", (folder_id,))

    def set_folder_scanned(self, folder_id: int, *, now: float | None = None) -> None:
        """Stamp `last_scan_at` after a completed scan of the folder."""
        with self.transaction() as conn:
            conn.execute("UPDATE folder SET last_scan_at = ? WHERE id = ?", (_now(now), folder_id))

    def remove_folder(self, folder_id: int) -> int:
        """Delete the folder, its sources, and the items left without any source. Returns items deleted."""
        with self.transaction() as conn:
            affected = self._items_of_folder(conn, folder_id)
            conn.execute("DELETE FROM folder WHERE id = ?", (folder_id,))
            deleted = self.delete_sourceless_items(affected)
            self.refresh_connected(affected)
        return deleted

    def folder_counts(self, folder_id: int) -> FolderCounts:
        """Items linked to the folder's sources and its sources per state."""
        with self._read() as conn:
            row = conn.execute(
                """
                SELECT
                    (SELECT COUNT(DISTINCT x.item_id) FROM item_source x JOIN source s ON s.id = x.source_id
                     WHERE s.folder_id = :f) AS items,
                    COUNT(*) AS sources,
                    COALESCE(SUM(state = 'missing'), 0) AS missing,
                    COALESCE(SUM(state = 'offline'), 0) AS offline
                FROM source WHERE folder_id = :f
                """,
                {"f": folder_id},
            ).fetchone()
        return FolderCounts(items=row["items"], sources=row["sources"], missing=row["missing"], offline=row["offline"])

    # -- sources --------------------------------------------------------------

    def get_source(self, source_id: int) -> Source | None:
        """The source with this id, or None."""
        with self._read() as conn:
            row = conn.execute("SELECT * FROM source WHERE id = ?", (source_id,)).fetchone()
        return _source(row) if row else None

    def get_source_by_path(self, folder_id: int, rel_path: str) -> Source | None:
        """The source at `rel_path` under the folder, or None."""
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM source WHERE folder_id = ? AND rel_path = ?", (folder_id, rel_path)
            ).fetchone()
        return _source(row) if row else None

    def folder_sources(self, folder_id: int) -> list[Source]:
        """Every source of the folder, any state, by path (the scanner diffs disk against this)."""
        with self._read() as conn:
            rows = conn.execute("SELECT * FROM source WHERE folder_id = ? ORDER BY rel_path", (folder_id,)).fetchall()
        return [_source(r) for r in rows]

    def find_sources_by_fingerprint(self, fingerprint: str) -> list[Source]:
        """Sources with this fingerprint, any folder and state, oldest first."""
        with self._read() as conn:
            rows = conn.execute("SELECT * FROM source WHERE fingerprint = ? ORDER BY id", (fingerprint,)).fetchall()
        return [_source(r) for r in rows]

    def insert_source(
        self,
        folder_id: int,
        rel_path: str,
        *,
        size: int,
        mtime: float,
        fingerprint: str,
        probe: SourceProbe | None = None,
        now: float | None = None,
    ) -> Source:
        """Record a newly seen file as a connected source."""
        p = probe or SourceProbe()
        ts = _now(now)
        with self.transaction() as conn:
            row = conn.execute(
                """
                INSERT INTO source(folder_id, rel_path, size, mtime, fingerprint, state, duration_s, width, height,
                                   video_codec, audio_codecs, bitrate, subtitles, first_seen_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, 'connected', ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING *
                """,
                (
                    folder_id,
                    rel_path,
                    size,
                    mtime,
                    fingerprint,
                    p.duration_s,
                    p.width,
                    p.height,
                    p.video_codec,
                    json.dumps(p.audio_codecs),
                    p.bitrate,
                    json.dumps(p.subtitles),
                    ts,
                    ts,
                ),
            ).fetchone()
        return _source(row)

    def update_source_probe(
        self, source_id: int, *, size: int, mtime: float, fingerprint: str, probe: SourceProbe
    ) -> Source:
        """Replace size, mtime, fingerprint and probe fields after the file changed on disk."""
        with self.transaction() as conn:
            row = conn.execute(
                """
                UPDATE source SET size = ?, mtime = ?, fingerprint = ?, duration_s = ?, width = ?, height = ?,
                                  video_codec = ?, audio_codecs = ?, bitrate = ?, subtitles = ?
                WHERE id = ? RETURNING *
                """,
                (
                    size,
                    mtime,
                    fingerprint,
                    probe.duration_s,
                    probe.width,
                    probe.height,
                    probe.video_codec,
                    json.dumps(probe.audio_codecs),
                    probe.bitrate,
                    json.dumps(probe.subtitles),
                    source_id,
                ),
            ).fetchone()
        if row is None:
            raise LibraryDBError(f"no source {source_id}")
        return _source(row)

    def reattach_source(
        self, source_id: int, *, folder_id: int, rel_path: str, size: int, mtime: float, now: float | None = None
    ) -> Source:
        """Point a source at the path its file was found under again (moved, renamed, remounted); reconnects it."""
        ts = _now(now)
        with self.transaction() as conn:
            row = conn.execute(
                """
                UPDATE source SET folder_id = ?, rel_path = ?, size = ?, mtime = ?, state = 'connected',
                                  last_seen_at = ?, missing_since = NULL
                WHERE id = ? RETURNING *
                """,
                (folder_id, rel_path, size, mtime, ts, source_id),
            ).fetchone()
            if row is None:
                raise LibraryDBError(f"no source {source_id}")
            self.refresh_connected(self._items_of_sources(conn, [source_id]))
        return _source(row)

    def mark_sources_seen(self, source_ids: Iterable[int], *, now: float | None = None) -> None:
        """Stamp sources as seen in this scan: connected, `last_seen_at = now`, no `missing_since`."""
        ids = _ids_json(source_ids)
        with self.transaction() as conn:
            reconnected = [
                r["id"]
                for r in conn.execute(
                    "SELECT id FROM source WHERE id IN (SELECT value FROM json_each(?)) AND state != 'connected'",
                    (ids,),
                ).fetchall()
            ]
            conn.execute(
                "UPDATE source SET state = 'connected', last_seen_at = ?, missing_since = NULL "
                "WHERE id IN (SELECT value FROM json_each(?))",
                (_now(now), ids),
            )
            if reconnected:
                self.refresh_connected(self._items_of_sources(conn, reconnected))

    def set_folder_sources_state(
        self,
        folder_id: int,
        state: SourceState,
        *,
        from_states: Iterable[SourceState] | None = None,
        now: float | None = None,
    ) -> int:
        """Set every source of the folder (optionally only those in `from_states`) to `state`. Returns count.

        `missing` stamps `missing_since` where it was empty; any other state clears it.
        """
        states = [s.value for s in (from_states or list(SourceState))]
        with self.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE source SET state = :state,
                    missing_since = CASE WHEN :state = 'missing' THEN COALESCE(missing_since, :now) END
                WHERE folder_id = :folder AND state != :state AND state IN (SELECT value FROM json_each(:states))
                """,
                {"state": state.value, "now": _now(now), "folder": folder_id, "states": json.dumps(states)},
            )
            if cur.rowcount:
                self.refresh_connected(self._items_of_folder(conn, folder_id))
        return cur.rowcount

    def mark_unseen_missing(self, folder_id: int, *, seen_since: float, now: float | None = None) -> int:
        """After a scan of an online folder: sources not seen since `seen_since` become missing. Returns count."""
        with self.transaction() as conn:
            changed = [
                r["id"]
                for r in conn.execute(
                    "UPDATE source SET state = 'missing', missing_since = ? "
                    "WHERE folder_id = ? AND last_seen_at < ? AND state != 'missing' RETURNING id",
                    (_now(now), folder_id, seen_since),
                ).fetchall()
            ]
            self.refresh_connected(self._items_of_sources(conn, changed))
        return len(changed)

    def mark_source_missing(self, source_id: int, *, now: float | None = None) -> bool:
        """One source's file is gone (found on play): `missing`, `missing_since` stamped, items' `connected` refreshed.

        Returns False when the source was already missing or does not exist.
        """
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE source SET state = 'missing', missing_since = COALESCE(missing_since, ?) "
                "WHERE id = ? AND state != 'missing'",
                (_now(now), source_id),
            )
            if cur.rowcount:
                self.refresh_connected(self._items_of_sources(conn, [source_id]))
        return cur.rowcount > 0

    def delete_source(self, source_id: int) -> None:
        """Forget one source and its links; its items stay (see `delete_sourceless_items`)."""
        with self.transaction() as conn:
            affected = self._items_of_sources(conn, [source_id])
            conn.execute("DELETE FROM source WHERE id = ?", (source_id,))
            self.refresh_connected(affected)

    def remove_missing(self, *, dry_run: bool = False) -> tuple[int, int]:
        """Delete missing sources and the items left without sources. Returns (sources, items).

        Offline sources are kept: their volume may come back. `dry_run` counts
        the same deletes and rolls them back.
        """
        with self.transaction() as conn:
            conn.execute("SAVEPOINT remove_missing")
            try:
                ids = [r["id"] for r in conn.execute("SELECT id FROM source WHERE state = 'missing'")]
                affected = self._items_of_sources(conn, ids)
                conn.execute("DELETE FROM source WHERE state = 'missing'")
                items = self.delete_sourceless_items(affected)
                self.refresh_connected(affected)
            except BaseException:
                conn.execute("ROLLBACK TO remove_missing")
                conn.execute("RELEASE remove_missing")
                raise
            if dry_run:
                conn.execute("ROLLBACK TO remove_missing")
            conn.execute("RELEASE remove_missing")
        return len(ids), items

    # -- items ----------------------------------------------------------------

    def get_item(self, item_id: int) -> Item | None:
        """The item with this id, or None."""
        with self._read() as conn:
            row = conn.execute("SELECT * FROM item WHERE id = ?", (item_id,)).fetchone()
        return _item(row) if row else None

    def find_item(
        self,
        kind: ItemKind,
        *,
        tmdb_id: int | None = None,
        tvdb_id: int | None = None,
        fallback_key: str | None = None,
    ) -> Item | None:
        """A movie by TMDB id or a series by TVDB id, else the item of that kind with the fallback key."""
        with self._read() as conn:
            row = None
            if kind is ItemKind.MOVIE and tmdb_id is not None:
                row = conn.execute("SELECT * FROM item WHERE kind = 'movie' AND tmdb_id = ?", (tmdb_id,)).fetchone()
            elif kind is ItemKind.SERIES and tvdb_id is not None:
                row = conn.execute("SELECT * FROM item WHERE kind = 'series' AND tvdb_id = ?", (tvdb_id,)).fetchone()
            if row is None and fallback_key is not None:
                row = conn.execute(
                    "SELECT * FROM item WHERE kind = ? AND fallback_key = ?", (kind.value, fallback_key)
                ).fetchone()
        return _item(row) if row else None

    def _insert_item(self, conn: sqlite3.Connection, now: float | None, **fields: Any) -> Item:
        ts = _now(now)
        fields.setdefault("sort_title", sort_title_for(fields["title"]))
        fields.update(added_at=ts, updated_at=ts)
        if isinstance(fields.get("genres"), list):
            fields["genres"] = json.dumps(fields["genres"])
        columns = ", ".join(fields)
        marks = ", ".join(f":{k}" for k in fields)
        row = conn.execute(f"INSERT INTO item({columns}) VALUES ({marks}) RETURNING *", fields).fetchone()
        item = _item(row)
        self._refresh_fts(conn, item.id)
        return item

    def _get_or_create_top(
        self,
        kind: ItemKind,
        provider_id: int | None,
        *,
        title: str,
        year: int | None,
        imdb_id: str | None,
        fallback_key: str | None,
        match_state: MatchState,
        now: float | None,
    ) -> tuple[Item, bool]:
        movie = kind is ItemKind.MOVIE
        id_column = "tmdb_id" if movie else "tvdb_id"
        with self.transaction() as conn:
            found = self.find_item(
                kind,
                tmdb_id=provider_id if movie else None,
                tvdb_id=None if movie else provider_id,
                fallback_key=fallback_key,
            )
            if found is not None:
                found_id = getattr(found, id_column)
                if provider_id is None or found_id is None or found_id == provider_id:
                    return found, False
                # The key belongs to another provider item: create this one without the key.
                fallback_key = None
            item = self._insert_item(
                conn,
                now,
                kind=kind.value,
                title=title,
                year=year,
                imdb_id=imdb_id,
                fallback_key=fallback_key,
                match_state=match_state.value,
                **{id_column: provider_id},
            )
        return item, True

    def get_or_create_movie(
        self,
        *,
        title: str,
        year: int | None = None,
        tmdb_id: int | None = None,
        imdb_id: str | None = None,
        fallback_key: str | None = None,
        match_state: MatchState = MatchState.UNMATCHED,
        now: float | None = None,
    ) -> tuple[Item, bool]:
        """The movie with this TMDB id, else with this fallback key, else a new one. Returns (item, created).

        A fallback-key hit without a TMDB id is returned as is: pinning the id on
        it (`update_item`) is the caller's call, since a `manual` match must stay.
        """
        return self._get_or_create_top(
            ItemKind.MOVIE,
            tmdb_id,
            title=title,
            year=year,
            imdb_id=imdb_id,
            fallback_key=fallback_key,
            match_state=match_state,
            now=now,
        )

    def get_or_create_series(
        self,
        *,
        title: str,
        year: int | None = None,
        tvdb_id: int | None = None,
        imdb_id: str | None = None,
        fallback_key: str | None = None,
        match_state: MatchState = MatchState.UNMATCHED,
        now: float | None = None,
    ) -> tuple[Item, bool]:
        """The series with this TVDB id, else with this fallback key, else a new one. Returns (item, created).

        Same fallback-key rule as `get_or_create_movie`.
        """
        return self._get_or_create_top(
            ItemKind.SERIES,
            tvdb_id,
            title=title,
            year=year,
            imdb_id=imdb_id,
            fallback_key=fallback_key,
            match_state=match_state,
            now=now,
        )

    def get_or_create_season(
        self, series_id: int, season_no: int, *, title: str | None = None, now: float | None = None
    ) -> tuple[Item, bool]:
        """Season `season_no` of the series, created when new ("Specials" for 0). Returns (item, created)."""
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM item WHERE kind = 'season' AND parent_id = ? AND season_no = ?", (series_id, season_no)
            ).fetchone()
            if row is not None:
                return _item(row), False
            default = "Specials" if season_no == 0 else f"Season {season_no}"
            item = self._insert_item(
                conn,
                now,
                kind=ItemKind.SEASON.value,
                parent_id=series_id,
                title=title or default,
                sort_title=f"{season_no:04d}",
                season_no=season_no,
            )
        return item, True

    def get_or_create_episode(
        self,
        season_id: int,
        episode_no: int,
        *,
        title: str | None = None,
        fallback_key: str | None = None,
        now: float | None = None,
    ) -> tuple[Item, bool]:
        """Episode `episode_no` of the season, created when new. Returns (item, created)."""
        with self.transaction() as conn:
            season = conn.execute("SELECT * FROM item WHERE id = ? AND kind = 'season'", (season_id,)).fetchone()
            if season is None:
                raise LibraryDBError(f"no season {season_id}")
            row = conn.execute(
                "SELECT * FROM item WHERE kind = 'episode' AND parent_id = ? AND episode_no = ?",
                (season_id, episode_no),
            ).fetchone()
            if row is not None:
                return _item(row), False
            item = self._insert_item(
                conn,
                now,
                kind=ItemKind.EPISODE.value,
                parent_id=season_id,
                title=title or f"Episode {episode_no}",
                sort_title=f"{season['season_no']:04d}-{episode_no:04d}",
                season_no=season["season_no"],
                episode_no=episode_no,
                fallback_key=fallback_key,
            )
        return item, True

    def update_item(self, item_id: int, update: ItemUpdate, *, now: float | None = None) -> Item:
        """Write the fields set on `update` (None clears); a new title re-derives `sort_title` unless given."""
        fields: dict[str, Any] = {k: getattr(update, k) for k in update.model_fields_set if k in _ITEM_UPDATE_COLUMNS}
        if "title" in fields and fields["title"] is None:
            raise LibraryDBError("an item title cannot be cleared")
        if "title" in fields and "sort_title" not in fields:
            fields["sort_title"] = sort_title_for(fields["title"])
        if "genres" in fields:
            fields["genres"] = json.dumps(fields["genres"] or [])
        if isinstance(fields.get("match_state"), MatchState):
            fields["match_state"] = fields["match_state"].value
        fields["updated_at"] = _now(now)
        assignments = ", ".join(f"{k} = :{k}" for k in fields)
        with self.transaction() as conn:
            row = conn.execute(
                f"UPDATE item SET {assignments} WHERE id = :item_id RETURNING *", {**fields, "item_id": item_id}
            ).fetchone()
            if row is None:
                raise LibraryDBError(f"no item {item_id}")
            self._refresh_fts(conn, item_id)
        return _item(row)

    def set_match_state(self, item_id: int, state: MatchState, *, now: float | None = None) -> Item:
        """Set how the item is matched (`manual` and `nfo` pin it against scans)."""
        return self.update_item(item_id, ItemUpdate(match_state=state), now=now)

    def link_source(self, item_id: int, source_id: int) -> None:
        """Link a source to an item (a multi-episode file links to each episode)."""
        with self.transaction() as conn:
            conn.execute("INSERT OR IGNORE INTO item_source(item_id, source_id) VALUES (?, ?)", (item_id, source_id))
            self.refresh_connected([item_id])

    def unlink_source(self, item_id: int, source_id: int) -> None:
        """Remove the link between a source and an item; both rows stay."""
        with self.transaction() as conn:
            conn.execute("DELETE FROM item_source WHERE item_id = ? AND source_id = ?", (item_id, source_id))
            self.refresh_connected([item_id])

    def item_sources(self, item_id: int) -> list[Source]:
        """Sources linked to the item, any state, by id."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT s.* FROM source s JOIN item_source x ON x.source_id = s.id WHERE x.item_id = ? ORDER BY s.id",
                (item_id,),
            ).fetchall()
        return [_source(r) for r in rows]

    def source_items(self, source_id: int) -> list[Item]:
        """Items the source is linked to, by id."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT i.* FROM item i JOIN item_source x ON x.item_id = i.id WHERE x.source_id = ? ORDER BY i.id",
                (source_id,),
            ).fetchall()
        return [_item(r) for r in rows]

    def children(self, item_id: int) -> list[Item]:
        """Seasons of a series or episodes of a season, in order."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM item WHERE parent_id = ? ORDER BY season_no, episode_no, id", (item_id,)
            ).fetchall()
        return [_item(r) for r in rows]

    def merge_items(self, from_id: int, into_id: int) -> Item:
        """Fold item `from_id` into `into_id` (same kind) and delete it; returns the merged item.

        Sources move over; credits move only when the target has none; per user
        the newer progress wins. Seasons and episodes of a series merge with the
        target's season / episode of the same number, or move under the target.
        The target keeps its metadata and the earlier `added_at`, and takes the
        fallback key when it has none, so later scans of those files land on it.
        """
        if from_id == into_id:
            raise LibraryDBError("cannot merge an item into itself")
        with self.transaction() as conn:
            src = self.get_item(from_id)
            dst = self.get_item(into_id)
            if src is None or dst is None:
                raise LibraryDBError(f"no item {from_id if src is None else into_id}")
            if src.kind is not dst.kind:
                raise LibraryDBError(f"cannot merge a {src.kind.value} into a {dst.kind.value}")
            self._merge(conn, src, dst)
            if dst.fallback_key is None and src.fallback_key is not None:
                conn.execute("UPDATE item SET fallback_key = ? WHERE id = ?", (src.fallback_key, dst.id))
            self.refresh_connected([dst.id])
            self._refresh_fts(conn, dst.id)
            merged = self.get_item(dst.id)
        assert merged is not None
        return merged

    def _merge(self, conn: sqlite3.Connection, src: Item, dst: Item) -> None:
        conn.execute(
            "INSERT OR IGNORE INTO item_source(item_id, source_id) "
            "SELECT ?, source_id FROM item_source WHERE item_id = ?",
            (dst.id, src.id),
        )
        if conn.execute("SELECT 1 FROM credit WHERE item_id = ? LIMIT 1", (dst.id,)).fetchone() is None:
            conn.execute("UPDATE credit SET item_id = ? WHERE item_id = ?", (dst.id, src.id))
        conn.execute(
            """
            INSERT INTO user_progress(user, item_id, position_s, duration_s, finished, last_source_id, updated_at)
            SELECT user, :dst, position_s, duration_s, finished, last_source_id, updated_at
            FROM user_progress WHERE item_id = :src
            ON CONFLICT(user, item_id) DO UPDATE SET
                position_s = excluded.position_s, duration_s = excluded.duration_s, finished = excluded.finished,
                last_source_id = excluded.last_source_id, updated_at = excluded.updated_at
            WHERE excluded.updated_at > user_progress.updated_at
            """,
            {"dst": dst.id, "src": src.id},
        )
        for child in self.children(src.id):
            if child.kind is ItemKind.SEASON:
                twin = conn.execute(
                    "SELECT * FROM item WHERE kind = 'season' AND parent_id = ? AND season_no = ?",
                    (dst.id, child.season_no),
                ).fetchone()
            else:
                twin = conn.execute(
                    "SELECT * FROM item WHERE kind = 'episode' AND parent_id = ? AND episode_no = ?",
                    (dst.id, child.episode_no),
                ).fetchone()
            if twin is not None:
                self._merge(conn, child, _item(twin))
            else:
                conn.execute("UPDATE item SET parent_id = ? WHERE id = ?", (dst.id, child.id))
        conn.execute("UPDATE item SET added_at = MIN(added_at, ?) WHERE id = ?", (src.added_at, dst.id))
        conn.execute("DELETE FROM item WHERE id = ?", (src.id,))
        self.refresh_connected([dst.id])

    def delete_sourceless_items(self, item_ids: Iterable[int] | None = None) -> int:
        """Delete movies and episodes without any source, then seasons and series left empty. Returns count.

        With `item_ids`, only those items and the parents of deleted ones are
        considered (not the children of a given season or series); without, the whole library.
        """
        given = set(item_ids) if item_ids is not None else None
        scope = "1" if given is None else "id IN (SELECT value FROM json_each(:ids))"
        with self.transaction() as conn:
            params: dict[str, Any] = {} if given is None else {"ids": _ids_json(given)}
            rows = conn.execute(
                f"""
                DELETE FROM item WHERE kind IN ('movie', 'episode') AND {scope}
                AND NOT EXISTS (SELECT 1 FROM item_source x WHERE x.item_id = item.id)
                RETURNING parent_id
                """,
                params,
            ).fetchall()
            deleted = len(rows)
            for kind in ("season", "series"):
                if given is not None:
                    given |= {r["parent_id"] for r in rows if r["parent_id"] is not None}
                    params = {"ids": _ids_json(given)}
                rows = conn.execute(
                    f"""
                    DELETE FROM item WHERE kind = '{kind}' AND {scope}
                    AND NOT EXISTS (SELECT 1 FROM item c WHERE c.parent_id = item.id)
                    RETURNING parent_id
                    """,
                    params,
                ).fetchall()
                deleted += len(rows)
        return deleted

    # -- connected rollup -----------------------------------------------------

    @staticmethod
    def _items_of_sources(conn: sqlite3.Connection, source_ids: Iterable[int]) -> list[int]:
        return [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT item_id FROM item_source WHERE source_id IN (SELECT value FROM json_each(?))",
                (_ids_json(source_ids),),
            )
        ]

    @staticmethod
    def _items_of_folder(conn: sqlite3.Connection, folder_id: int) -> list[int]:
        return [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT x.item_id FROM item_source x JOIN source s ON s.id = x.source_id "
                "WHERE s.folder_id = ?",
                (folder_id,),
            )
        ]

    def refresh_connected(self, item_ids: Iterable[int] | None = None) -> None:
        """Recompute `connected` for the items and roll it up: episode -> season -> series.

        A movie or episode is connected when one of its sources is; a season when
        one of its episodes is; a series when one of its seasons is. A given season
        or series is recomputed from all its episodes. None recomputes the library.
        """
        leaf_sql = (
            "UPDATE item SET connected = EXISTS (SELECT 1 FROM item_source x JOIN source s ON s.id = x.source_id "
            "WHERE x.item_id = item.id AND s.state = 'connected') WHERE kind IN ('movie', 'episode') AND {scope}"
        )
        parent_sql = (
            "UPDATE item SET connected = EXISTS (SELECT 1 FROM item c WHERE c.parent_id = item.id AND c.connected = 1) "
            "WHERE kind = '{kind}' AND {scope}"
        )
        in_ids = "id IN (SELECT value FROM json_each(?))"
        with self.transaction() as conn:
            if item_ids is None:
                conn.execute(leaf_sql.format(scope="1"))
                conn.execute(parent_sql.format(kind="season", scope="1"))
                conn.execute(parent_sql.format(kind="series", scope="1"))
                return
            rows = conn.execute(
                f"SELECT id, kind, parent_id FROM item WHERE {in_ids}", (_ids_json(item_ids),)
            ).fetchall()
            if not rows:
                return
            by_kind: dict[str, set[int]] = {k.value: set() for k in ItemKind}
            for r in rows:
                by_kind[r["kind"]].add(r["id"])
            seasons = by_kind["season"] | self._child_ids(conn, by_kind["series"], "season")
            leaves = by_kind["movie"] | by_kind["episode"] | self._child_ids(conn, seasons, "episode")
            conn.execute(leaf_sql.format(scope=in_ids), (_ids_json(leaves),))
            seasons |= self._parent_ids(conn, by_kind["episode"])
            conn.execute(parent_sql.format(kind="season", scope=in_ids), (_ids_json(seasons),))
            series = by_kind["series"] | self._parent_ids(conn, seasons)
            conn.execute(parent_sql.format(kind="series", scope=in_ids), (_ids_json(series),))

    @staticmethod
    def _child_ids(conn: sqlite3.Connection, parent_ids: set[int], kind: str) -> set[int]:
        if not parent_ids:
            return set()
        return {
            r[0]
            for r in conn.execute(
                "SELECT id FROM item WHERE kind = ? AND parent_id IN (SELECT value FROM json_each(?))",
                (kind, _ids_json(parent_ids)),
            )
        }

    @staticmethod
    def _parent_ids(conn: sqlite3.Connection, item_ids: set[int]) -> set[int]:
        if not item_ids:
            return set()
        return {
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT parent_id FROM item WHERE parent_id IS NOT NULL "
                "AND id IN (SELECT value FROM json_each(?))",
                (_ids_json(item_ids),),
            )
        }

    # -- credits and search index ---------------------------------------------

    def replace_credits(self, item_id: int, credits: Iterable[Credit]) -> None:
        """Replace the item's credits (and its search text, which includes the cast)."""
        with self.transaction() as conn:
            conn.execute("DELETE FROM credit WHERE item_id = ?", (item_id,))
            conn.executemany(
                'INSERT INTO credit(item_id, person, role, "character", ord, profile) VALUES (?, ?, ?, ?, ?, ?)',
                [(item_id, c.person, c.role.value, c.character, c.ord, c.profile) for c in credits],
            )
            self._refresh_fts(conn, item_id)

    def item_credits(self, item_id: int) -> list[Credit]:
        """The item's credits by billing order."""
        with self._read() as conn:
            rows = conn.execute(
                'SELECT person, role, "character", ord, profile FROM credit WHERE item_id = ? ORDER BY ord, id',
                (item_id,),
            ).fetchall()
        return [
            Credit(person=r["person"], role=r["role"], character=r["character"], ord=r["ord"], profile=r["profile"])
            for r in rows
        ]

    def refresh_fts(self, item_id: int) -> None:
        """Rebuild the item's search row from its titles, overview and cast (writers call this already)."""
        with self.transaction() as conn:
            self._refresh_fts(conn, item_id)

    @staticmethod
    def _refresh_fts(conn: sqlite3.Connection, item_id: int) -> None:
        conn.execute("DELETE FROM item_fts WHERE rowid = ?", (item_id,))
        conn.execute(
            """
            INSERT INTO item_fts(rowid, title, original_title, overview, "cast")
            SELECT i.id, i.title, i.original_title, i.overview,
                   (SELECT group_concat(c.person, ' ') FROM credit c WHERE c.item_id = i.id AND c.role = 'cast')
            FROM item i WHERE i.id = ? AND i.kind != 'season'
            """,
            (item_id,),
        )

    # -- metadata enrichment bookkeeping --------------------------------------

    @staticmethod
    def _descendant_where(condition: str) -> str:
        """SQL: a season or episode `c` of the series `i` meets `condition`; both levels walk `item_parent`."""
        return (
            f"(EXISTS (SELECT 1 FROM item c WHERE c.parent_id = i.id AND {condition}) "
            "OR EXISTS (SELECT 1 FROM item s JOIN item c ON c.parent_id = s.id "
            f"WHERE s.parent_id = i.id AND {condition}))"
        )

    def metadata_pending(self, kind: ItemKind, *, retry_before: float, limit: int | None = None) -> list[Item]:
        """Movies or series the provider pass should visit, by id.

        An item is pending without metadata (unmatched, or a pinned id never
        fetched); a series also when one of its seasons or episodes has none.
        Items whose last lookup found nothing (`metadata_attempted_at`) wait
        until `retry_before`.
        """
        waiting = (
            "{t}.metadata_at IS NULL AND ({t}.metadata_attempted_at IS NULL OR {t}.metadata_attempted_at < :retry)"
        )
        with self._read() as conn:
            rows = conn.execute(
                f"""
                SELECT i.* FROM item i WHERE i.kind = :kind AND (
                    ({waiting.format(t="i")})
                    OR (i.metadata_at IS NOT NULL AND {self._descendant_where(waiting.format(t="c"))})
                ) ORDER BY i.id LIMIT :limit
                """,
                {"kind": kind.value, "retry": retry_before, "limit": -1 if limit is None else limit},
            ).fetchall()
        return [_item(r) for r in rows]

    def artwork_pending(self, kind: ItemKind, *, limit: int | None = None) -> list[Item]:
        """Movies or series (or a series with a season or episode) whose local art was never looked for, by id."""
        with self._read() as conn:
            rows = conn.execute(
                f"""
                SELECT i.* FROM item i WHERE i.kind = :kind AND (
                    i.art_checked_at IS NULL OR {self._descendant_where("c.art_checked_at IS NULL")}
                ) ORDER BY i.id LIMIT :limit
                """,
                {"kind": kind.value, "limit": -1 if limit is None else limit},
            ).fetchall()
        return [_item(r) for r in rows]

    def set_metadata_attempted(self, item_ids: Iterable[int], at: float | None) -> None:
        """Stamp (or with None clear) when a provider lookup last found nothing for the items."""
        with self.transaction() as conn:
            conn.execute(
                "UPDATE item SET metadata_attempted_at = ? WHERE id IN (SELECT value FROM json_each(?))",
                (at, _ids_json(item_ids)),
            )

    def set_art_checked(self, item_ids: Iterable[int], at: float | None) -> None:
        """Stamp (or with None clear) when the items' local sidecar art was last looked for."""
        with self.transaction() as conn:
            conn.execute(
                "UPDATE item SET art_checked_at = ? WHERE id IN (SELECT value FROM json_each(?))",
                (at, _ids_json(item_ids)),
            )

    def enrich_marks(self, item_id: int) -> tuple[float | None, float | None]:
        """(`metadata_attempted_at`, `art_checked_at`) of the item; (None, None) when it does not exist."""
        with self._read() as conn:
            row = conn.execute(
                "SELECT metadata_attempted_at, art_checked_at FROM item WHERE id = ?", (item_id,)
            ).fetchone()
        return (row[0], row[1]) if row else (None, None)

    # -- progress -------------------------------------------------------------

    def get_progress(self, user: str, item_id: int) -> ItemProgress | None:
        """Where `user` stopped in the movie or episode, or None if never started."""
        with self._read() as conn:
            row = conn.execute("SELECT * FROM user_progress WHERE user = ? AND item_id = ?", (user, item_id)).fetchone()
        return _progress(row) if row else None

    def put_progress(
        self,
        user: str,
        item_id: int,
        position_s: float,
        *,
        duration_s: float | None = None,
        source_id: int | None = None,
        finished: bool | None = None,
        now: float | None = None,
    ) -> ItemProgress:
        """Record the position; near the end (same tail rule as folder-browser progress) counts as finished.

        Without `duration_s` the last known duration of the item is kept and used.
        """
        with self.transaction() as conn:
            if duration_s is None:
                prev = conn.execute(
                    "SELECT duration_s FROM user_progress WHERE user = ? AND item_id = ?", (user, item_id)
                ).fetchone()
                duration_s = prev["duration_s"] if prev else None
            position = round(max(0.0, position_s), 1)
            if duration_s:
                position = min(position, duration_s)
            if finished is None:
                tail = min(FINISHED_TAIL_S, (duration_s or 0.0) * FINISHED_TAIL_RATIO)
                finished = bool(duration_s) and position >= (duration_s or 0.0) - tail
            row = conn.execute(
                """
                INSERT INTO user_progress(user, item_id, position_s, duration_s, finished, last_source_id, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user, item_id) DO UPDATE SET
                    position_s = excluded.position_s, duration_s = excluded.duration_s,
                    finished = excluded.finished, last_source_id = excluded.last_source_id,
                    updated_at = excluded.updated_at
                RETURNING *
                """,
                (user, item_id, position, duration_s, int(finished), source_id, _now(now)),
            ).fetchone()
        progress = _progress(row)
        assert progress is not None
        return progress

    def delete_progress(self, user: str, item_id: int) -> None:
        """Forget the position so the item starts from the beginning."""
        with self.transaction() as conn:
            conn.execute("DELETE FROM user_progress WHERE user = ? AND item_id = ?", (user, item_id))

    # -- listings for the API -------------------------------------------------

    @staticmethod
    def _cards(
        conn: sqlite3.Connection, *, where: str, order: str, params: dict[str, Any], join: str = ""
    ) -> list[ItemCardRow]:
        rows = conn.execute(
            f"""
            SELECT i.*, {_PROGRESS_COLS}, {_SERIES_COUNT_COLS}
            FROM item i {join}
            LEFT JOIN user_progress p ON p.item_id = i.id AND p.user = :user
            WHERE {where} ORDER BY {order} LIMIT :limit OFFSET :offset
            """,
            {"offset": 0, **params},
        ).fetchall()
        return [_card(r) for r in rows]

    @staticmethod
    def _episode_rows(
        conn: sqlite3.Connection, *, where: str, order: str, params: dict[str, Any], join: str = ""
    ) -> list[EpisodeRow]:
        rows = conn.execute(
            f"""
            SELECT i.*, {_EPISODE_REF_COLS}, {_PROGRESS_COLS}
            FROM item i {join}
            JOIN item se ON se.id = i.parent_id
            JOIN item sr ON sr.id = se.parent_id
            LEFT JOIN user_progress p ON p.item_id = i.id AND p.user = :user
            WHERE i.kind = 'episode' AND {where} ORDER BY {order} LIMIT :limit
            """,
            {"limit": -1, **params},
        ).fetchall()
        return [_episode(r) for r in rows]

    def list_items(
        self,
        kind: ItemKind,
        *,
        user: str | None = None,
        sort: SortKey = "title",
        order: SortOrder = "asc",
        genre: str | None = None,
        connected_only: bool = False,
        offset: int = 0,
        limit: int = 60,
    ) -> ItemPage:
        """One page of movies or series with the total, sorted, filtered by genre and connected state."""
        if kind not in (ItemKind.MOVIE, ItemKind.SERIES):
            raise LibraryDBError(f"cannot list {kind.value} items as a page")
        order_sql = _ORDER_SQL.get((sort, order))
        if order_sql is None:
            raise LibraryDBError(f"unknown sort {sort!r} {order!r}")
        conditions = ["i.kind = :kind"]
        if connected_only:
            conditions.append("i.connected = 1")
        if genre:
            conditions.append("EXISTS (SELECT 1 FROM json_each(i.genres) g WHERE g.value = :genre)")
        where = " AND ".join(conditions)
        params: dict[str, Any] = {
            "kind": kind.value,
            "genre": genre,
            "user": user,
            "offset": max(0, offset),
            "limit": max(0, limit),
        }
        with self._read() as conn:
            total = conn.execute(f"SELECT COUNT(*) FROM item i WHERE {where}", params).fetchone()[0]
            cards = self._cards(conn, where=where, order=order_sql, params=params)
        return ItemPage(items=cards, total=total, offset=params["offset"], limit=params["limit"])

    def list_movies(self, **kwargs: Any) -> ItemPage:
        """`list_items(ItemKind.MOVIE, ...)`."""
        return self.list_items(ItemKind.MOVIE, **kwargs)

    def list_series(self, **kwargs: Any) -> ItemPage:
        """`list_items(ItemKind.SERIES, ...)`."""
        return self.list_items(ItemKind.SERIES, **kwargs)

    def genres(self, kind: ItemKind) -> list[str]:
        """Distinct genres of the movies or series, alphabetical."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT DISTINCT g.value FROM item i, json_each(i.genres) g WHERE i.kind = ? "
                "ORDER BY g.value COLLATE NOCASE",
                (kind.value,),
            ).fetchall()
        return [r[0] for r in rows]

    def seasons(self, series_id: int, *, user: str | None = None) -> list[SeasonRow]:
        """Seasons of a series by number, with episode, connected and watched counts."""
        with self._read() as conn:
            rows = conn.execute(
                """
                SELECT i.*,
                    (SELECT COUNT(*) FROM item e WHERE e.parent_id = i.id AND e.kind = 'episode') AS c_episodes,
                    (SELECT COUNT(*) FROM item e WHERE e.parent_id = i.id AND e.kind = 'episode' AND e.connected = 1)
                        AS c_connected,
                    (SELECT COUNT(*) FROM item e
                     JOIN user_progress up ON up.item_id = e.id AND up.user = :user AND up.finished = 1
                     WHERE e.parent_id = i.id AND e.kind = 'episode') AS c_watched
                FROM item i WHERE i.parent_id = :series AND i.kind = 'season' ORDER BY i.season_no
                """,
                {"series": series_id, "user": user},
            ).fetchall()
        return [
            SeasonRow(
                item=_item(r),
                episode_count=r["c_episodes"],
                connected_count=r["c_connected"],
                watched_count=r["c_watched"],
            )
            for r in rows
        ]

    def episodes(self, season_id: int, *, user: str | None = None) -> list[EpisodeRow]:
        """Episodes of a season by number."""
        with self._read() as conn:
            return self._episode_rows(
                conn,
                where="i.parent_id = :season",
                order="i.episode_no, i.id",
                params={"season": season_id, "user": user},
            )

    def recent_movies(self, *, limit: int = 20, user: str | None = None) -> list[ItemCardRow]:
        """Movies most recently added first."""
        with self._read() as conn:
            return self._cards(
                conn,
                where="i.kind = 'movie'",
                order=_ORDER_SQL[("added", "desc")],
                params={"user": user, "limit": limit},
            )

    def recent_episodes(self, *, limit: int = 20, user: str | None = None) -> list[EpisodeRow]:
        """Episodes most recently added first."""
        with self._read() as conn:
            return self._episode_rows(
                conn, where="1", order=_ORDER_SQL[("added", "desc")], params={"user": user, "limit": limit}
            )

    def continue_watching(self, user: str, *, limit: int = 20) -> list[ItemCardRow | EpisodeRow]:
        """Movies and episodes the user started and has not finished, most recently watched first."""
        with self._read() as conn:
            rows = conn.execute(
                f"""
                SELECT i.*, {_PROGRESS_COLS}, {_EPISODE_REF_COLS}
                FROM user_progress p JOIN item i ON i.id = p.item_id
                LEFT JOIN item se ON i.kind = 'episode' AND se.id = i.parent_id
                LEFT JOIN item sr ON sr.id = se.parent_id
                WHERE p.user = :user AND p.finished = 0 AND p.position_s > 0 AND i.kind IN ('movie', 'episode')
                ORDER BY p.updated_at DESC, i.id DESC LIMIT :limit
                """,
                {"user": user, "limit": limit},
            ).fetchall()
        return [
            _episode(r)
            if r["kind"] == ItemKind.EPISODE.value
            else ItemCardRow(item=_item(r), progress=_progress(r, "p_"))
            for r in rows
        ]

    def search(self, query: str, *, user: str | None = None, limit: int = 20) -> SearchResults:
        """Full-text search over titles, original titles, overviews and cast; each kind best match first."""
        match = _fts_query(query)
        if not match:
            return SearchResults()
        join = "JOIN item_fts ON item_fts.rowid = i.id"
        params: dict[str, Any] = {"q": match, "user": user, "limit": limit}
        with self._read() as conn:
            movies, series = (
                self._cards(
                    conn,
                    join=join,
                    where=f"item_fts MATCH :q AND i.kind = '{kind}'",
                    order="item_fts.rank, i.id",
                    params=params,
                )
                for kind in ("movie", "series")
            )
            episodes = self._episode_rows(
                conn, join=join, where="item_fts MATCH :q", order="item_fts.rank, i.id", params=params
            )
        return SearchResults(movies=movies, series=series, episodes=episodes)

    def item_detail(self, item_id: int, *, user: str | None = None) -> ItemDetailData | None:
        """The detail page of an item: credits, ranked sources, progress, parents and next episode."""
        with self._read() as conn:
            item = self.get_item(item_id)
            if item is None:
                return None
            sources = self.item_sources(item_id) if item.kind in (ItemKind.MOVIE, ItemKind.EPISODE) else []
            ranked = rank_sources(sources)
            ranked_ids = {s.id for s in ranked}
            rest = sorted((s for s in sources if s.id not in ranked_ids), key=lambda s: (s.state.value, s.id))
            folders = {
                r["id"]: _folder(r)
                for r in conn.execute(
                    "SELECT * FROM folder WHERE id IN (SELECT value FROM json_each(?))",
                    (_ids_json(s.folder_id for s in sources),),
                )
            }
            season = series = None
            next_episode = None
            if item.kind is ItemKind.EPISODE and item.parent_id is not None:
                season = self.get_item(item.parent_id)
                series = self.get_item(season.parent_id) if season and season.parent_id is not None else None
                if series is not None:
                    following = self._episode_rows(
                        conn,
                        where="se.parent_id = :series AND (i.season_no, i.episode_no) > (:season_no, :episode_no)",
                        order="i.season_no, i.episode_no, i.id",
                        params={
                            "series": series.id,
                            "season_no": item.season_no,
                            "episode_no": item.episode_no,
                            "user": user,
                            "limit": 1,
                        },
                    )
                    next_episode = following[0] if following else None
            elif item.kind is ItemKind.SEASON and item.parent_id is not None:
                series = self.get_item(item.parent_id)
            return ItemDetailData(
                item=item,
                credits=self.item_credits(item_id),
                sources=[*ranked, *rest],
                default_source_id=ranked[0].id if ranked else None,
                folders=folders,
                progress=self.get_progress(user, item_id) if user is not None else None,
                series=series,
                season=season,
                next_episode=next_episode,
            )
