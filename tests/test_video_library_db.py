"""`library.db`: schema + migrations, repository rules, rollups, merges, listings, default source."""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from maneki.video.library import db as db_mod
from maneki.video.library.db import LibraryDB, LibraryDBError
from maneki.video.library.models import (
    Credit,
    CreditRole,
    EpisodeRow,
    FolderType,
    Item,
    ItemCardRow,
    ItemKind,
    ItemUpdate,
    LibraryFolder,
    MatchState,
    Source,
    SourceProbe,
    SourceState,
    best_source,
    rank_sources,
)


@pytest.fixture
def db(tmp_path: Path) -> Iterator[LibraryDB]:
    lib = LibraryDB(tmp_path / "data" / "library.db")
    yield lib
    lib.close()


@pytest.fixture
def movies(db: LibraryDB) -> LibraryFolder:
    return db.upsert_folder("/media/Movies", FolderType.MOVIES)


@pytest.fixture
def series_folder(db: LibraryDB) -> LibraryFolder:
    return db.upsert_folder("/media/TV", FolderType.SERIES)


def _source(db: LibraryDB, folder: LibraryFolder, rel_path: str, **probe: object) -> Source:
    return db.insert_source(
        folder.id,
        rel_path,
        size=1000,
        mtime=1.0,
        fingerprint=f"1000:{rel_path}",
        probe=SourceProbe.model_validate(probe),
    )


def _movie(db: LibraryDB, folder: LibraryFolder, title: str, rel_path: str | None = None) -> Item:
    item, _ = db.get_or_create_movie(title=title, fallback_key=title.lower())
    if rel_path is not None:
        db.link_source(item.id, _source(db, folder, rel_path).id)
    return db.get_item(item.id) or item


def _episode(db: LibraryDB, folder: LibraryFolder, show: str, season: int, ep: int) -> Item:
    series, _ = db.get_or_create_series(title=show, fallback_key=show.lower())
    season_item, _ = db.get_or_create_season(series.id, season)
    episode, _ = db.get_or_create_episode(season_item.id, ep)
    db.link_source(episode.id, _source(db, folder, f"{show}/S{season:02d}E{ep:02d}.mkv").id)
    return episode


def _connected(db: LibraryDB, item_id: int) -> bool:
    item = db.get_item(item_id)
    assert item is not None
    return item.connected


# -- open / migrate -------------------------------------------------------------


def test_open_twice_is_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "library.db"
    with LibraryDB(path) as first:
        folder = first.upsert_folder("/m", FolderType.MOVIES)
        movie = _movie(first, folder, "Heat", "Heat.mkv")
        first.put_progress("alice", movie.id, 600.0, duration_s=6000.0)
        objects = first._conn.execute("SELECT type, name FROM sqlite_master ORDER BY name").fetchall()
    with LibraryDB(path) as second:
        assert second.schema_version == db_mod.SCHEMA_VERSION
        assert second._conn.execute("SELECT type, name FROM sqlite_master ORDER BY name").fetchall() == objects
        assert second.get_item(movie.id) == movie
        progress = second.get_progress("alice", movie.id)
        assert progress is not None and progress.position_s == 600.0


def test_wal_and_foreign_keys_on(db: LibraryDB) -> None:
    assert db._conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert db._conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_schema_bump_migrates_in_place_and_keeps_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "library.db"
    with LibraryDB(path) as lib:
        folder = lib.upsert_folder("/m", FolderType.MOVIES)
        movie = _movie(lib, folder, "Heat", "Heat.mkv")
        lib.put_progress("alice", movie.id, 42.0)
        lib.update_item(movie.id, ItemUpdate(match_state=MatchState.MANUAL, tmdb_id=949))

    calls: list[int] = []

    def add_tagline(conn: sqlite3.Connection) -> None:
        calls.append(1)
        conn.execute("ALTER TABLE item ADD COLUMN tagline TEXT")
        conn.execute("UPDATE item SET tagline = 'migrated'")

    current = db_mod.SCHEMA_VERSION
    monkeypatch.setattr(db_mod, "SCHEMA_VERSION", current + 1)
    monkeypatch.setitem(db_mod.MIGRATIONS, current, add_tagline)
    with LibraryDB(path) as lib:
        assert lib.schema_version == current + 1
        assert lib._conn.execute("SELECT tagline FROM item WHERE id = ?", (movie.id,)).fetchone()[0] == "migrated"
        kept = lib.get_item(movie.id)
        assert kept is not None and kept.match_state is MatchState.MANUAL and kept.tmdb_id == 949
        assert lib.get_progress("alice", movie.id) is not None
        assert [s.rel_path for s in lib.item_sources(movie.id)] == ["Heat.mkv"]
    with LibraryDB(path) as lib:  # already at the new version: the step does not run again
        assert lib.schema_version == current + 1
    assert calls == [1]


def test_newer_schema_is_refused_and_file_kept(tmp_path: Path) -> None:
    path = tmp_path / "library.db"
    with LibraryDB(path) as lib:
        lib.set_meta("schema_version", "99")
    with pytest.raises(LibraryDBError, match="v99"):
        LibraryDB(path)
    assert path.exists()


def test_open_uses_configured_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MANEKI_LIBRARY_DATA_DIR", str(tmp_path / "lib"))
    from maneki.settings import reset_settings_cache

    reset_settings_cache()
    with LibraryDB.open() as lib:
        assert lib.path == tmp_path / "lib" / "library.db"
    assert (tmp_path / "lib" / "library.db").exists()


# -- folders and sources --------------------------------------------------------


def test_upsert_folder_by_path(db: LibraryDB) -> None:
    first = db.upsert_folder("/media/A", FolderType.MOVIES)
    again = db.upsert_folder("/media/A", FolderType.SERIES)
    assert again.id == first.id and again.type is FolderType.SERIES
    assert [f.path for f in db.list_folders()] == ["/media/A"]
    db.set_folder_online(first.id, True, now=50.0)
    db.set_folder_scanned(first.id, now=60.0)
    db.set_folder_online(first.id, False)
    folder = db.get_folder_by_path("/media/A")
    assert folder is not None
    assert (folder.online, folder.last_online_at, folder.last_scan_at) == (False, 50.0, 60.0)


def test_source_lifecycle(db: LibraryDB, movies: LibraryFolder) -> None:
    other = db.upsert_folder("/media/Other", FolderType.MOVIES)
    src = db.insert_source(movies.id, "a.mkv", size=10, mtime=1.0, fingerprint="10:abc", now=100.0)
    assert db.get_source_by_path(movies.id, "a.mkv") == src
    assert src.state is SourceState.CONNECTED and src.first_seen_at == 100.0

    probed = db.update_source_probe(
        src.id,
        size=11,
        mtime=2.0,
        fingerprint="11:def",
        probe=SourceProbe(width=1920, height=1080, video_codec="h264", audio_codecs=["aac"], duration_s=60.0),
    )
    assert (probed.size, probed.width, probed.audio_codecs) == (11, 1920, ["aac"])
    assert db.find_sources_by_fingerprint("11:def") == [probed]

    assert db.mark_unseen_missing(movies.id, seen_since=200.0, now=210.0) == 1
    missing = db.get_source(src.id)
    assert missing is not None and missing.state is SourceState.MISSING and missing.missing_since == 210.0

    moved = db.reattach_source(src.id, folder_id=other.id, rel_path="b/a.mkv", size=11, mtime=3.0, now=300.0)
    assert (moved.folder_id, moved.rel_path, moved.state, moved.missing_since) == (
        other.id,
        "b/a.mkv",
        SourceState.CONNECTED,
        None,
    )
    assert db.get_source_by_path(movies.id, "a.mkv") is None

    assert db.set_folder_sources_state(other.id, SourceState.OFFLINE) == 1
    db.mark_sources_seen([src.id], now=400.0)
    seen = db.get_source(src.id)
    assert seen is not None and seen.state is SourceState.CONNECTED and seen.last_seen_at == 400.0


def test_offline_folder_keeps_missing_sources_missing(db: LibraryDB, movies: LibraryFolder) -> None:
    gone = _source(db, movies, "gone.mkv")
    here = _source(db, movies, "here.mkv")
    db.mark_sources_seen([here.id], now=time.time() + 10)
    db.mark_unseen_missing(movies.id, seen_since=time.time() + 5)
    db.set_folder_sources_state(movies.id, SourceState.OFFLINE, from_states=[SourceState.CONNECTED])
    states = {s.rel_path: s.state for s in db.folder_sources(movies.id)}
    assert states == {"gone.mkv": SourceState.MISSING, "here.mkv": SourceState.OFFLINE}
    assert gone.id != here.id


def test_remove_folder_cascades_sources_and_empty_items(db: LibraryDB, movies: LibraryFolder) -> None:
    backup = db.upsert_folder("/backup", FolderType.MOVIES)
    tv = db.upsert_folder("/tv", FolderType.SERIES)
    only_here = _movie(db, movies, "Alien", "Alien.mkv")
    db.put_progress("alice", only_here.id, 10.0)
    twice = _movie(db, movies, "Heat", "Heat.mkv")
    db.link_source(twice.id, _source(db, backup, "Heat.mkv").id)
    episode = _episode(db, tv, "Lost", 1, 1)
    counts = db.folder_counts(movies.id)
    assert (counts.items, counts.sources, counts.missing, counts.offline) == (2, 2, 0, 0)

    assert db.remove_folder(movies.id) == 1
    assert db.get_item(only_here.id) is None
    assert db.get_progress("alice", only_here.id) is None
    assert [s.folder_id for s in db.item_sources(twice.id)] == [backup.id]
    assert db.get_item(episode.id) is not None

    db.remove_folder(tv.id)  # the episode, its season and its series go with it
    assert db.list_items(ItemKind.SERIES).total == 0
    assert db._conn.execute("SELECT COUNT(*) FROM item WHERE kind IN ('season', 'episode')").fetchone()[0] == 0


# -- items ----------------------------------------------------------------------


def test_get_or_create_by_provider_id_or_fallback_key(db: LibraryDB) -> None:
    by_key, created = db.get_or_create_movie(title="Heat", year=1995, fallback_key="heat|1995")
    assert created and by_key.match_state is MatchState.UNMATCHED and by_key.sort_title == "heat"
    again, created = db.get_or_create_movie(title="Heat", fallback_key="heat|1995")
    assert again.id == by_key.id and not created

    pinned, created = db.get_or_create_movie(
        title="Heat", tmdb_id=949, fallback_key="heat|1995", match_state=MatchState.NFO
    )
    assert pinned.id == by_key.id and not created  # key hit without an id: the caller pins it

    db.update_item(by_key.id, ItemUpdate(tmdb_id=949, match_state=MatchState.NFO))
    other, created = db.get_or_create_movie(title="Heat (1986)", tmdb_id=1234, fallback_key="heat|1995")
    assert created and other.id != by_key.id and other.fallback_key is None and other.tmdb_id == 1234
    assert db.get_or_create_movie(title="x", tmdb_id=949)[0].id == by_key.id

    show, _ = db.get_or_create_series(title="The Office", tvdb_id=73244)
    assert show.sort_title == "office"
    season, created = db.get_or_create_season(show.id, 0)
    assert created and season.title == "Specials"
    assert db.get_or_create_season(show.id, 0) == (season, False)
    ep, created = db.get_or_create_episode(season.id, 3)
    assert created and (ep.season_no, ep.episode_no, ep.parent_id) == (0, 3, season.id)
    assert db.get_or_create_episode(season.id, 3) == (ep, False)


def test_unique_provider_ids(db: LibraryDB) -> None:
    db.get_or_create_movie(title="A", tmdb_id=1)
    b, _ = db.get_or_create_movie(title="B", tmdb_id=2)
    with pytest.raises(sqlite3.IntegrityError):
        db.update_item(b.id, ItemUpdate(tmdb_id=1))
    assert db.get_item(b.id) == b  # rolled back


def test_update_item_writes_only_set_fields(db: LibraryDB) -> None:
    movie, _ = db.get_or_create_movie(title="Alien", year=1979, fallback_key="alien|1979")
    updated = db.update_item(
        movie.id, ItemUpdate(title="The Thing", genres=["Horror"], overview="Antarctica", year=None), now=5.0
    )
    assert updated.title == "The Thing" and updated.sort_title == "thing"
    assert updated.genres == ["Horror"] and updated.year is None and updated.updated_at == 5.0
    assert updated.fallback_key == "alien|1979"  # not set: untouched
    assert [c.item.id for c in db.search("antarc").movies] == [movie.id]
    assert db.search("alien").movies == []
    assert db.set_match_state(movie.id, MatchState.MANUAL).match_state is MatchState.MANUAL


def test_merge_moves_sources_credits_progress_and_deletes(db: LibraryDB, movies: LibraryFolder) -> None:
    target = _movie(db, movies, "Heat", "Heat.1080p.mkv")
    db.update_item(target.id, ItemUpdate(tmdb_id=949, match_state=MatchState.MATCHED, fallback_key=None))
    db.put_progress("alice", target.id, 100.0, now=10.0)
    loose, _ = db.get_or_create_movie(title="heat", fallback_key="heat|1995")
    loose_src = _source(db, movies, "Heat.720p.mkv")
    db.link_source(loose.id, loose_src.id)
    db.replace_credits(loose.id, [Credit(person="Al Pacino", role=CreditRole.CAST, character="Hanna", ord=0)])
    db.put_progress("alice", loose.id, 2000.0, now=20.0)  # newer: wins
    db.put_progress("bob", loose.id, 300.0, now=5.0)

    merged = db.merge_items(loose.id, target.id)
    assert db.get_item(loose.id) is None
    assert merged.tmdb_id == 949 and merged.fallback_key == "heat|1995"
    assert merged.added_at == min(target.added_at, loose.added_at)
    assert sorted(s.rel_path for s in db.item_sources(target.id)) == ["Heat.1080p.mkv", "Heat.720p.mkv"]
    assert [c.person for c in db.item_credits(target.id)] == ["Al Pacino"]
    alice = db.get_progress("alice", target.id)
    bob = db.get_progress("bob", target.id)
    assert alice is not None and alice.position_s == 2000.0
    assert bob is not None and bob.position_s == 300.0
    assert [c.item.id for c in db.search("pacino").movies] == [target.id]


def test_merge_keeps_target_credits_and_newer_target_progress(db: LibraryDB) -> None:
    target, _ = db.get_or_create_movie(title="A", tmdb_id=1)
    loose, _ = db.get_or_create_movie(title="A", fallback_key="a")
    db.replace_credits(target.id, [Credit(person="Kept", role=CreditRole.DIRECTOR)])
    db.replace_credits(loose.id, [Credit(person="Dropped", role=CreditRole.CAST)])
    db.put_progress("alice", target.id, 50.0, now=30.0)
    db.put_progress("alice", loose.id, 10.0, now=20.0)
    db.merge_items(loose.id, target.id)
    assert [c.person for c in db.item_credits(target.id)] == ["Kept"]
    progress = db.get_progress("alice", target.id)
    assert progress is not None and progress.position_s == 50.0
    assert db._conn.execute("SELECT COUNT(*) FROM credit").fetchone()[0] == 1


def test_merge_series_merges_and_moves_episodes(db: LibraryDB, series_folder: LibraryFolder) -> None:
    a_e1 = _episode(db, series_folder, "lost", 1, 1)
    a_e2 = _episode(db, series_folder, "lost", 1, 2)
    a_s3 = _episode(db, series_folder, "lost", 3, 1)
    a_series = db.find_item(ItemKind.SERIES, fallback_key="lost")
    assert a_series is not None
    db.put_progress("alice", a_e2.id, 30.0)
    b_series, _ = db.get_or_create_series(title="Lost", tvdb_id=73739, match_state=MatchState.MATCHED)
    b_season, _ = db.get_or_create_season(b_series.id, 1)
    b_e1, _ = db.get_or_create_episode(b_season.id, 1, title="Pilot (1)")

    db.merge_items(a_series.id, b_series.id)
    assert db.get_item(a_series.id) is None
    assert db.get_item(a_e1.id) is None  # merged into b_e1
    assert [s.rel_path for s in db.item_sources(b_e1.id)] == ["lost/S01E01.mkv"]
    moved = db.get_item(a_e2.id)
    assert moved is not None and moved.parent_id == b_season.id
    assert db.get_progress("alice", a_e2.id) is not None
    seasons = db.seasons(b_series.id)
    assert [(s.item.season_no, s.episode_count) for s in seasons] == [(1, 2), (3, 1)]
    assert db.get_item(a_s3.id) is not None
    assert _connected(db, b_series.id) and _connected(db, b_e1.id)


def test_merge_rejects_mismatched_kinds(db: LibraryDB) -> None:
    movie, _ = db.get_or_create_movie(title="A")
    show, _ = db.get_or_create_series(title="A")
    with pytest.raises(LibraryDBError):
        db.merge_items(movie.id, show.id)
    with pytest.raises(LibraryDBError):
        db.merge_items(movie.id, movie.id)


def test_delete_sourceless_items(db: LibraryDB, movies: LibraryFolder, series_folder: LibraryFolder) -> None:
    keep = _movie(db, movies, "Keep", "keep.mkv")
    orphan, _ = db.get_or_create_movie(title="Orphan")
    ep = _episode(db, series_folder, "Show", 1, 1)
    src = db.item_sources(ep.id)[0]
    db.delete_source(src.id)
    assert db.get_item(ep.id) is not None  # items outlive their sources until cleanup
    assert db.delete_sourceless_items() == 4  # orphan movie, episode, its season, its series
    assert db.get_item(keep.id) is not None and db.get_item(orphan.id) is None
    assert db.list_items(ItemKind.SERIES).total == 0


def test_remove_missing_dry_run_and_real(db: LibraryDB, movies: LibraryFolder) -> None:
    offline_folder = db.upsert_folder("/usb", FolderType.MOVIES)
    gone = _movie(db, movies, "Gone", "gone.mkv")
    half = _movie(db, movies, "Half", "half.mkv")
    db.link_source(half.id, _source(db, movies, "half-copy.mkv").id)
    away = _movie(db, offline_folder, "Away", "away.mkv")
    for src in db.item_sources(gone.id) + [s for s in db.item_sources(half.id) if s.rel_path == "half.mkv"]:
        db._conn.execute("UPDATE source SET state = 'missing' WHERE id = ?", (src.id,))
    db.set_folder_sources_state(offline_folder.id, SourceState.OFFLINE)

    assert db.remove_missing(dry_run=True) == (2, 1)
    assert db.get_item(gone.id) is not None and len(db.item_sources(half.id)) == 2
    assert db.remove_missing() == (2, 1)
    assert db.get_item(gone.id) is None
    assert [s.rel_path for s in db.item_sources(half.id)] == ["half-copy.mkv"]
    assert db.get_item(away.id) is not None


# -- connected rollup -----------------------------------------------------------


def test_refresh_connected_movie(db: LibraryDB, movies: LibraryFolder) -> None:
    usb = db.upsert_folder("/usb", FolderType.MOVIES)
    movie = _movie(db, movies, "Heat", "Heat.mkv")
    db.link_source(movie.id, _source(db, usb, "Heat.mkv").id)
    assert _connected(db, movie.id)

    db.mark_unseen_missing(movies.id, seen_since=time.time() + 10)  # file gone from the online folder
    assert _connected(db, movie.id)  # the copy on the usb disk still plays
    db.set_folder_sources_state(usb.id, SourceState.OFFLINE)
    assert not _connected(db, movie.id)

    db.mark_sources_seen([s.id for s in db.folder_sources(usb.id)])
    assert _connected(db, movie.id)


def test_refresh_connected_rolls_up_episode_season_series(db: LibraryDB) -> None:
    disk_a = db.upsert_folder("/a", FolderType.SERIES)
    disk_b = db.upsert_folder("/b", FolderType.SERIES)
    s1e1 = _episode(db, disk_a, "Lost", 1, 1)
    s2e1 = _episode(db, disk_b, "Lost", 2, 1)
    series = db.find_item(ItemKind.SERIES, fallback_key="lost")
    assert series is not None
    season1, season2 = (s.item for s in db.seasons(series.id))
    assert all(_connected(db, i) for i in (s1e1.id, s2e1.id, season1.id, season2.id, series.id))

    db.set_folder_sources_state(disk_a.id, SourceState.OFFLINE)
    assert not _connected(db, s1e1.id) and not _connected(db, season1.id)
    assert _connected(db, season2.id) and _connected(db, series.id)

    db.mark_unseen_missing(disk_b.id, seen_since=time.time() + 10)
    assert not _connected(db, s2e1.id) and not _connected(db, season2.id) and not _connected(db, series.id)

    db.mark_sources_seen([s.id for s in db.folder_sources(disk_a.id)])
    assert _connected(db, s1e1.id) and _connected(db, season1.id) and _connected(db, series.id)
    assert not _connected(db, season2.id)


def test_refresh_connected_whole_library_repairs_drift(db: LibraryDB, movies: LibraryFolder) -> None:
    movie = _movie(db, movies, "Heat", "Heat.mkv")
    db._conn.execute("UPDATE item SET connected = 0")
    db.refresh_connected()
    assert _connected(db, movie.id)
    db._conn.execute("UPDATE source SET state = 'offline'")
    db.refresh_connected([movie.id])
    assert not _connected(db, movie.id)


def test_unlink_source_disconnects(db: LibraryDB, movies: LibraryFolder) -> None:
    movie = _movie(db, movies, "Heat", "Heat.mkv")
    src = db.item_sources(movie.id)[0]
    assert [i.id for i in db.source_items(src.id)] == [movie.id]
    db.unlink_source(movie.id, src.id)
    assert not _connected(db, movie.id) and db.get_source(src.id) is not None


# -- progress -------------------------------------------------------------------


def test_progress_put_get_delete(db: LibraryDB, movies: LibraryFolder) -> None:
    movie = _movie(db, movies, "Heat", "Heat.mkv")
    src = db.item_sources(movie.id)[0]
    assert db.get_progress("alice", movie.id) is None
    p = db.put_progress("alice", movie.id, 123.456, duration_s=6000.0, source_id=src.id, now=1.0)
    assert (p.position_s, p.finished, p.last_source_id, p.updated_at) == (123.5, False, src.id, 1.0)
    near_end = db.put_progress("alice", movie.id, 5950.0)  # duration remembered
    assert near_end.finished and near_end.duration_s == 6000.0
    assert db.get_progress("bob", movie.id) is None
    db.delete_progress("alice", movie.id)
    assert db.get_progress("alice", movie.id) is None


def test_concurrent_writers_share_one_connection(db: LibraryDB, movies: LibraryFolder) -> None:
    items = [_movie(db, movies, f"M{i}", f"m{i}.mkv") for i in range(8)]
    errors: list[BaseException] = []

    def work(item: Item) -> None:
        try:
            for pos in range(50):
                db.put_progress("alice", item.id, float(pos))
                db.list_movies(user="alice", limit=5)
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(item,)) for item in items]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert all((p := db.get_progress("alice", i.id)) is not None and p.position_s == 49.0 for i in items)


# -- listings -------------------------------------------------------------------


def _library(db: LibraryDB) -> dict[str, Item]:
    folder = db.upsert_folder("/m", FolderType.MOVIES)
    out: dict[str, Item] = {}
    for n, (title, year, genres, connected) in enumerate(
        [
            ("The Thing", 1982, ["Horror", "Sci-Fi"], True),
            ("Alien", 1979, ["Horror"], True),
            ("Zodiac", 2007, ["Crime"], False),
            ("Brazil", None, ["Sci-Fi"], True),
        ]
    ):
        movie, _ = db.get_or_create_movie(title=title, year=year, fallback_key=title, now=float(n))
        src = _source(db, folder, f"{title}.mkv")
        db.link_source(movie.id, src.id)
        if not connected:
            db._conn.execute("UPDATE source SET state = 'missing' WHERE id = ?", (src.id,))
            db.refresh_connected([movie.id])
        out[title] = db.update_item(movie.id, ItemUpdate(genres=genres))
    return out


def _titles(cards: list[ItemCardRow]) -> list[str]:
    return [c.item.title for c in cards]


def test_movies_page_sort_filter_and_paging(db: LibraryDB) -> None:
    lib = _library(db)
    assert _titles(db.list_movies().items) == ["Alien", "Brazil", "The Thing", "Zodiac"]
    assert _titles(db.list_movies(order="desc").items) == ["Zodiac", "The Thing", "Brazil", "Alien"]
    assert _titles(db.list_movies(sort="year").items) == ["Alien", "The Thing", "Zodiac", "Brazil"]
    assert _titles(db.list_movies(sort="year", order="desc").items) == ["Zodiac", "The Thing", "Alien", "Brazil"]
    assert _titles(db.list_movies(sort="added", order="desc").items) == ["Brazil", "Zodiac", "Alien", "The Thing"]
    assert _titles(db.list_movies(genre="Horror").items) == ["Alien", "The Thing"]
    page = db.list_movies(connected_only=True, offset=1, limit=1)
    assert (_titles(page.items), page.total, page.offset, page.limit) == (["Brazil"], 3, 1, 1)
    assert db.genres(ItemKind.MOVIE) == ["Crime", "Horror", "Sci-Fi"]

    db.put_progress("alice", lib["Alien"].id, 60.0)
    cards = {c.item.title: c for c in db.list_movies(user="alice").items}
    assert cards["Alien"].progress is not None and cards["Brazil"].progress is None
    assert all(c.progress is None for c in db.list_movies(user="bob").items)
    with pytest.raises(LibraryDBError):
        db.list_items(ItemKind.EPISODE)


def test_series_listing_seasons_episodes_and_detail(db: LibraryDB, series_folder: LibraryFolder) -> None:
    e1 = _episode(db, series_folder, "Lost", 1, 1)
    e2 = _episode(db, series_folder, "Lost", 1, 2)
    e3 = _episode(db, series_folder, "Lost", 2, 1)
    db.put_progress("alice", e1.id, 100.0, duration_s=100.0)  # finished
    db._conn.execute("UPDATE source SET state = 'missing' WHERE rel_path = 'Lost/S01E02.mkv'")
    db.refresh_connected([e2.id])

    (card,) = db.list_series(user="alice").items
    assert (card.item.title, card.episode_count, card.unwatched_count, card.progress) == ("Lost", 3, 2, None)
    seasons = db.seasons(card.item.id, user="alice")
    assert [(s.item.season_no, s.episode_count, s.connected_count, s.watched_count) for s in seasons] == [
        (1, 2, 1, 1),
        (2, 1, 1, 0),
    ]
    episodes = db.episodes(seasons[0].item.id, user="alice")
    assert [(e.item.episode_no, e.series_title, e.season_id) for e in episodes] == [
        (1, "Lost", seasons[0].item.id),
        (2, "Lost", seasons[0].item.id),
    ]
    assert episodes[0].progress is not None and episodes[0].progress.finished

    detail = db.item_detail(e2.id, user="alice")
    assert detail is not None
    assert detail.series is not None and detail.series.id == card.item.id
    assert detail.season is not None and detail.season.id == seasons[0].item.id
    assert detail.next_episode is not None and detail.next_episode.item.id == e3.id
    assert detail.default_source_id is None  # its only source is missing
    assert [s.state for s in detail.sources] == [SourceState.MISSING]
    last = db.item_detail(e3.id)
    assert last is not None and last.next_episode is None


def test_item_detail_ranks_sources(db: LibraryDB, movies: LibraryFolder) -> None:
    usb = db.upsert_folder("/usb", FolderType.MOVIES)
    movie, _ = db.get_or_create_movie(title="Heat")
    sd = _source(db, movies, "heat-sd.mkv", width=720, height=480, video_codec="h264", audio_codecs=["aac"])
    hd = _source(db, movies, "heat-hd.mkv", width=1920, height=1080, video_codec="h264", audio_codecs=["aac"])
    uhd = _source(db, usb, "heat-uhd.mkv", width=3840, height=2160, video_codec="hevc", audio_codecs=["eac3"])
    for src in (sd, hd, uhd):
        db.link_source(movie.id, src.id)
    db.set_folder_sources_state(usb.id, SourceState.OFFLINE)
    db.replace_credits(
        movie.id,
        [
            Credit(person="Michael Mann", role=CreditRole.DIRECTOR, ord=1),
            Credit(person="Al Pacino", role=CreditRole.CAST, character="Hanna", ord=0),
        ],
    )
    db.put_progress("alice", movie.id, 5.0)
    detail = db.item_detail(movie.id, user="alice")
    assert detail is not None
    assert [s.id for s in detail.sources] == [hd.id, sd.id, uhd.id]
    assert detail.default_source_id == hd.id
    assert set(detail.folders) == {movies.id, usb.id}
    assert [c.person for c in detail.credits] == ["Al Pacino", "Michael Mann"]
    assert detail.progress is not None and detail.series is None and detail.next_episode is None
    assert db.item_detail(999_999) is None


def test_home_rows(db: LibraryDB, movies: LibraryFolder, series_folder: LibraryFolder) -> None:
    lib = _library(db)
    e1 = _episode(db, series_folder, "Lost", 1, 1)
    e2 = _episode(db, series_folder, "Lost", 1, 2)
    assert _titles(db.recent_movies(limit=2)) == ["Brazil", "Zodiac"]
    assert [e.item.id for e in db.recent_episodes(limit=5)] == [e2.id, e1.id]

    db.put_progress("alice", lib["Alien"].id, 60.0, now=10.0)
    db.put_progress("alice", e1.id, 30.0, now=20.0)
    db.put_progress("alice", e2.id, 100.0, duration_s=100.0, now=30.0)  # finished: not continued
    db.put_progress("alice", lib["Brazil"].id, 0.0, now=40.0)  # never really started
    db.put_progress("bob", lib["Zodiac"].id, 60.0, now=50.0)
    rows = db.continue_watching("alice")
    assert [type(r) for r in rows] == [EpisodeRow, ItemCardRow]
    assert isinstance(rows[0], EpisodeRow) and rows[0].item.id == e1.id and rows[0].series_title == "Lost"
    assert rows[1].item.id == lib["Alien"].id and rows[1].progress is not None


def test_search_groups_by_kind_with_prefixes_and_cast(db: LibraryDB, series_folder: LibraryFolder) -> None:
    lib = _library(db)
    ep = _episode(db, series_folder, "Alien Worlds", 1, 1)
    db.update_item(ep.id, ItemUpdate(title="Aliens among us", overview="Ripley returns"))
    db.replace_credits(lib["Alien"].id, [Credit(person="Sigourney Weaver", role=CreditRole.CAST)])

    hits = db.search("ali")
    assert _titles(hits.movies) == ["Alien"]
    assert _titles(hits.series) == ["Alien Worlds"]
    assert [e.item.id for e in hits.episodes] == [ep.id]
    assert _titles(db.search("weaver").movies) == ["Alien"]
    assert _titles(db.search("ripley").movies) == []
    empty = db.search('"* OR -')  # FTS syntax in the query is not an error
    assert empty.movies == [] and empty.series == [] and empty.episodes == []


def test_deleting_items_drops_their_search_rows(db: LibraryDB, series_folder: LibraryFolder) -> None:
    ep = _episode(db, series_folder, "Lost", 1, 1)
    db.delete_source(db.item_sources(ep.id)[0].id)
    db.delete_sourceless_items()
    assert db._conn.execute("SELECT COUNT(*) FROM item_fts").fetchone()[0] == 0


# -- performance ----------------------------------------------------------------


def test_movies_page_over_5k_items_uses_indexes(db: LibraryDB) -> None:
    folder = db.upsert_folder("/m", FolderType.MOVIES)
    with db.transaction():
        for n in range(5000):
            movie, _ = db.get_or_create_movie(title=f"Movie {n:05d}", year=1950 + n % 70, fallback_key=f"m{n}")
            db.link_source(movie.id, _source(db, folder, f"m{n}.mkv").id)
            db.update_item(movie.id, ItemUpdate(genres=["Drama"] if n % 3 else ["Comedy"]))
            db.put_progress("alice", movie.id, 10.0)

    statements: list[str] = []
    db._conn.set_trace_callback(statements.append)
    page = db.list_movies(user="alice", limit=60)
    db._conn.set_trace_callback(None)
    assert page.total == 5000 and len(page.items) == 60
    (select_page,) = [s for s in statements if "LIMIT" in s and s.lstrip().startswith("SELECT")]
    plan = " | ".join(r[3] for r in db._conn.execute(f"EXPLAIN QUERY PLAN {select_page}"))
    assert "USING INDEX item_kind_title" in plan, plan
    assert "TEMP B-TREE" not in plan, plan

    worst = 0.0
    for kwargs in (
        {},
        {"sort": "year", "order": "desc"},
        {"sort": "added", "order": "desc"},
        {"genre": "Comedy", "connected_only": True},
        {"offset": 4900},
    ):
        started = time.perf_counter()
        db.list_movies(user="alice", **kwargs)
        worst = max(worst, time.perf_counter() - started)
    assert worst < 0.5, f"slowest movies page took {worst * 1000:.0f} ms"


# -- default source -------------------------------------------------------------


def _src(sid: int, **kw: object) -> Source:
    base: dict[str, object] = {
        "id": sid,
        "folder_id": 1,
        "rel_path": f"{sid}.mkv",
        "size": 1,
        "mtime": 0.0,
        "fingerprint": str(sid),
        "state": SourceState.CONNECTED,
        "first_seen_at": 0.0,
        "last_seen_at": 0.0,
    }
    return Source.model_validate(base | kw)


def test_rank_sources_resolution_then_codec_then_bitrate() -> None:
    sources = [
        _src(1, width=1280, height=720, video_codec="h264", audio_codecs=["aac"], bitrate=9_000_000),
        _src(2, width=1920, height=1080, video_codec="mpeg4", audio_codecs=["aac"], bitrate=20_000_000),
        _src(3, width=1920, height=800, video_codec="h264", audio_codecs=["ac3", "dts"], bitrate=8_000_000),
        _src(4, width=1920, height=1080, video_codec="h264", audio_codecs=["dts"], bitrate=30_000_000),
        _src(5, width=1920, height=1080, video_codec="hevc", audio_codecs=["mp3"], bitrate=10_000_000),
        _src(6, width=3840, height=2160, video_codec="hevc", audio_codecs=["truehd"], state=SourceState.MISSING),
        _src(7, width=3840, height=2160, video_codec="av1", audio_codecs=["aac"], state=SourceState.OFFLINE),
    ]
    # 1080 class (scope 1920x800 included) first; friendly codecs before dts / mpeg4; then bitrate.
    assert [s.id for s in rank_sources(sources)] == [5, 3, 4, 2, 1]
    best = best_source(sources)
    assert best is not None and best.id == 5


def test_rank_sources_ties_and_unknowns() -> None:
    sources = [_src(9), _src(8), _src(10, video_codec="h264")]  # nothing probed yet
    assert [s.id for s in rank_sources(sources)] == [10, 8, 9]  # h264 with no audio is friendly; then by id


def test_rank_sources_without_connected_source() -> None:
    sources = [_src(1, state=SourceState.MISSING, height=2160), _src(2, state=SourceState.OFFLINE)]
    assert rank_sources(sources) == []
    assert best_source(sources) is None
    assert best_source([]) is None
