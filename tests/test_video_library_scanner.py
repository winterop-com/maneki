"""Library folder scanner: indexing, change detection, moves, missing and offline states."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from maneki.video.library import scanner
from maneki.video.library.config import FolderConfig, LibrarySettings
from maneki.video.library.db import LibraryDB
from maneki.video.library.fingerprint import fingerprint as real_fingerprint
from maneki.video.library.models import FolderType, Item, ItemKind, LibraryFolder, MatchState, SourceProbe, SourceState
from maneki.video.library.scanner import (
    check_folders_online,
    folder_is_online,
    scan_all,
    scan_folder,
    sync_folders,
)


class Calls:
    """Counts fingerprint reads and probes the scanner makes."""

    def __init__(self) -> None:
        self.hashed: list[Path] = []
        self.probed: list[Path] = []


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> Calls:
    counter = Calls()

    def fake_fingerprint(path: Path, size: int) -> str:
        counter.hashed.append(path)
        return real_fingerprint(path, size)

    def fake_probe(path: Path) -> SourceProbe:
        counter.probed.append(path)
        return SourceProbe(duration_s=60.0, width=1920, height=1080, video_codec="h264", audio_codecs=["aac"])

    monkeypatch.setattr(scanner, "fingerprint", fake_fingerprint)
    monkeypatch.setattr(scanner, "probe_source", fake_probe)
    return counter


@pytest.fixture
def db(tmp_path: Path) -> Iterator[LibraryDB]:
    lib = LibraryDB(tmp_path / "data" / "library.db")
    yield lib
    lib.close()


def _video(path: Path, content: str | None = None) -> Path:
    """A tiny stand-in media file; its content (and so its fingerprint) defaults to its name."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((content or path.name).encode() * 64)
    return path


def _settings(*folders: tuple[Path, FolderType]) -> LibrarySettings:
    return LibrarySettings(folders=[FolderConfig(path=p, type=t) for p, t in folders])


def _folder(db: LibraryDB, path: Path) -> LibraryFolder:
    folder = db.get_folder_by_path(path)
    assert folder is not None
    return folder


def _items(db: LibraryDB, kind: ItemKind) -> list[Item]:
    return [card.item for card in db.list_items(kind, limit=500).items]


def _source_at(db: LibraryDB, folder: Path, rel_path: str) -> int:
    source = db.get_source_by_path(_folder(db, folder).id, rel_path)
    assert source is not None
    return source.id


def _linked(db: LibraryDB, source_id: int) -> list[int]:
    return [item.id for item in db.source_items(source_id)]


def _write_nfo(path: Path, xml: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'<?xml version="1.0" encoding="UTF-8"?>\n{xml}\n', encoding="utf-8")


@pytest.fixture
def library(tmp_path: Path) -> tuple[Path, Path]:
    movies = tmp_path / "Movies"
    tv = tmp_path / "TV"
    _video(movies / "Heat (1995)" / "Heat.1995.1080p.BluRay.x264.mkv")
    _video(movies / "Heat (1995)" / "Heat-trailer.mkv")  # extra
    _video(movies / "Alien (1979)" / "Alien.mkv")
    _write_nfo(
        movies / "Alien (1979)" / "movie.nfo",
        '<movie><title>Alien</title><year>1979</year><plot>Space.</plot><uniqueid type="tmdb">348</uniqueid></movie>',
    )
    _video(movies / ".hidden.mkv")
    _video(movies / "Heat (1995)" / "notes.txt")
    season1 = tv / "Severance (2022)" / "Season 01"
    _video(season1 / "Severance.S01E01.mkv")
    _video(season1 / "Severance.S01E02E03.mkv")
    _video(tv / "Severance (2022)" / "Season 02" / "Severance.S02E01.mkv")
    _video(season1 / "behind the curtain.mkv")  # no episode number
    _write_nfo(
        tv / "Severance (2022)" / "tvshow.nfo",
        '<tvshow><title>Severance</title><uniqueid type="tvdb">371980</uniqueid></tvshow>',
    )
    return movies, tv


def test_first_scan_builds_items_and_sources_then_rescan_reads_nothing(
    db: LibraryDB, library: tuple[Path, Path], calls: Calls
) -> None:
    movies, tv = library
    settings = _settings((movies, FolderType.MOVIES), (tv, FolderType.SERIES))

    first = scan_all(db, settings)

    by_folder = {r.folder_id: r for r in first}
    movie_report = by_folder[_folder(db, movies).id]
    tv_report = by_folder[_folder(db, tv).id]
    assert (movie_report.added, movie_report.errors) == (2, [])
    assert tv_report.added == 3
    assert len(tv_report.errors) == 1 and "behind the curtain.mkv" in tv_report.errors[0]
    assert len(calls.hashed) == 5 and len(calls.probed) == 5

    titles = {m.title: m for m in _items(db, ItemKind.MOVIE)}
    assert set(titles) == {"Alien", "Heat"}
    assert (titles["Alien"].tmdb_id, titles["Alien"].match_state, titles["Alien"].overview) == (
        348,
        MatchState.NFO,
        "Space.",
    )
    assert titles["Heat"].match_state is MatchState.UNMATCHED
    assert titles["Heat"].fallback_key == "movie:heat:1995"
    assert all(m.connected for m in titles.values())

    (series,) = _items(db, ItemKind.SERIES)
    assert (series.title, series.tvdb_id, series.match_state, series.connected) == (
        "Severance",
        371980,
        MatchState.NFO,
        True,
    )
    seasons = db.children(series.id)
    assert [s.season_no for s in seasons] == [1, 2]
    assert [e.episode_no for e in db.children(seasons[0].id)] == [1, 2, 3]
    multi = _source_at(db, tv, "Severance (2022)/Season 01/Severance.S01E02E03.mkv")
    assert sorted(i.episode_no or 0 for i in db.source_items(multi)) == [2, 3]
    heat = db.item_sources(titles["Heat"].id)
    assert [(s.width, s.height, s.duration_s, s.state) for s in heat] == [(1920, 1080, 60.0, SourceState.CONNECTED)]

    calls.hashed.clear()
    calls.probed.clear()
    second = scan_all(db, settings)

    assert calls.hashed == [] and calls.probed == []
    assert [(r.added, r.changed, r.reattached, r.missing, r.unchanged) for r in second] == [
        (0, 0, 0, 0, 2),
        (0, 0, 0, 0, 3),
    ]
    assert len(_items(db, ItemKind.MOVIE)) == 2


@pytest.mark.parametrize("order", ["source_first", "target_first"])
def test_move_to_another_folder_keeps_source_and_item(db: LibraryDB, tmp_path: Path, calls: Calls, order: str) -> None:
    a = tmp_path / "A"
    b = tmp_path / "B"
    b.mkdir()
    movie = _video(a / "Heat (1995)" / "Heat.1995.mkv")
    folders = [(a, FolderType.MOVIES), (b, FolderType.MOVIES)]
    settings = _settings(*(folders if order == "source_first" else folders[::-1]))
    scan_all(db, settings)
    source_id = _source_at(db, a, "Heat (1995)/Heat.1995.mkv")
    linked = _linked(db, source_id)
    calls.probed.clear()

    shutil.move(movie.parent, b / "Heat (1995)")
    reports = scan_all(db, settings)

    moved = db.get_source(source_id)
    assert moved is not None
    assert (moved.folder_id, moved.rel_path, moved.state) == (
        _folder(db, b).id,
        "Heat (1995)/Heat.1995.mkv",
        SourceState.CONNECTED,
    )
    assert _linked(db, source_id) == linked
    assert sum(r.reattached for r in reports) == 1
    assert sum(r.added for r in reports) == 0
    assert calls.probed == []  # same bytes: the stored probe is kept
    assert len(_items(db, ItemKind.MOVIE)) == 1


def test_rename_inside_a_folder_keeps_source(db: LibraryDB, tmp_path: Path, calls: Calls) -> None:
    movies = tmp_path / "Movies"
    old = _video(movies / "heat.mkv")
    settings = _settings((movies, FolderType.MOVIES))
    scan_all(db, settings)
    source_id = _source_at(db, movies, "heat.mkv")

    old.rename(movies / "Heat (1995).mkv")
    report = scan_folder(db, _folder(db, movies))

    assert (report.reattached, report.added, report.missing) == (1, 0, 0)
    source = db.get_source(source_id)
    assert source is not None and source.rel_path == "Heat (1995).mkv"


def test_deleted_file_goes_missing_and_reconnects_when_restored(db: LibraryDB, tmp_path: Path, calls: Calls) -> None:
    movies = tmp_path / "Movies"
    movie = _video(movies / "Heat (1995)" / "Heat.mkv")
    _video(movies / "Alien (1979)" / "Alien.mkv")
    settings = _settings((movies, FolderType.MOVIES))
    scan_all(db, settings)
    source_id = _source_at(db, movies, "Heat (1995)/Heat.mkv")
    (heat_id,) = _linked(db, source_id)

    parked = tmp_path / "parked.mkv"
    shutil.move(movie, parked)
    (report,) = scan_all(db, settings)

    gone = db.get_source(source_id)
    assert gone is not None and gone.state is SourceState.MISSING and gone.missing_since is not None
    assert report.missing == 1
    heat = db.get_item(heat_id)
    assert heat is not None and not heat.connected

    shutil.move(parked, movie)
    (report,) = scan_all(db, settings)

    back = db.get_source(source_id)
    assert back is not None and back.state is SourceState.CONNECTED and back.missing_since is None
    assert (report.unchanged, report.missing) == (2, 0)
    heat = db.get_item(heat_id)
    assert heat is not None and heat.connected


def test_folder_that_disappears_goes_offline_and_comes_back(
    db: LibraryDB, library: tuple[Path, Path], tmp_path: Path, calls: Calls
) -> None:
    movies, tv = library
    settings = _settings((movies, FolderType.MOVIES), (tv, FolderType.SERIES))
    scan_all(db, settings)
    items_before = {i.id for i in _items(db, ItemKind.MOVIE) + _items(db, ItemKind.SERIES)}

    unmounted = tmp_path / "unmounted"
    tv.rename(unmounted)
    reports = scan_all(db, settings)

    tv_folder = _folder(db, tv)
    assert not tv_folder.online
    assert {r.folder_id: r.online for r in reports}[tv_folder.id] is False
    tv_sources = db.folder_sources(tv_folder.id)
    assert tv_sources and {s.state for s in tv_sources} == {SourceState.OFFLINE}
    assert {i.id for i in _items(db, ItemKind.MOVIE) + _items(db, ItemKind.SERIES)} == items_before
    (series,) = _items(db, ItemKind.SERIES)
    assert not series.connected
    assert all(s.state is SourceState.CONNECTED for s in db.folder_sources(_folder(db, movies).id))

    calls.hashed.clear()
    unmounted.rename(tv)
    reports = scan_all(db, settings)

    assert _folder(db, tv).online
    assert {s.state for s in db.folder_sources(tv_folder.id)} == {SourceState.CONNECTED}
    (series,) = _items(db, ItemKind.SERIES)
    assert series.connected
    assert calls.hashed == []


def test_same_movie_in_two_folders_is_one_item_with_two_sources(db: LibraryDB, tmp_path: Path, calls: Calls) -> None:
    a = tmp_path / "A"
    b = tmp_path / "B"
    # Fallback key: same title and year, different files.
    _video(a / "Heat (1995)" / "Heat.1995.1080p.mkv", "heat 1080p")
    _video(b / "Heat.1995.720p.mkv", "heat 720p")
    # `.nfo` id: different names, same TMDB id.
    _video(a / "The Matrix (1999)" / "The.Matrix.mkv", "matrix a")
    _write_nfo(a / "The Matrix (1999)" / "movie.nfo", '<movie><uniqueid type="tmdb">603</uniqueid></movie>')
    _video(b / "Matrix" / "matrix-remux.mkv", "matrix b")
    _write_nfo(b / "Matrix" / "matrix-remux.nfo", '<movie><uniqueid type="tmdb">603</uniqueid></movie>')

    scan_all(db, _settings((a, FolderType.MOVIES), (b, FolderType.MOVIES)))

    movies = _items(db, ItemKind.MOVIE)
    assert len(movies) == 2
    for movie in movies:
        sources = db.item_sources(movie.id)
        assert len(sources) == 2
        assert {s.folder_id for s in sources} == {_folder(db, a).id, _folder(db, b).id}
    matrix = next(m for m in movies if m.tmdb_id == 603)
    assert matrix.match_state is MatchState.NFO


def test_folder_type_change_moves_its_sources_to_items_of_the_new_type(
    db: LibraryDB, tmp_path: Path, calls: Calls
) -> None:
    shows, movies = tmp_path / "Shows", tmp_path / "Movies"
    e1 = _video(shows / "Severance (2022)" / "Season 01" / "Severance.S01E01.mkv")
    _video(shows / "Severance (2022)" / "Season 01" / "Severance.S01E02.mkv")
    _video(shows / "Heat (1995)" / "Heat.1995.mkv", "heat a")
    _video(movies / "Heat (1995)" / "Heat.1995.720p.mkv", "heat b")
    as_movies = _settings((shows, FolderType.MOVIES), (movies, FolderType.MOVIES))
    scan_all(db, as_movies)
    # Both episodes land on one "Severance" movie; Heat has a source in each folder.
    assert sorted(m.title for m in _items(db, ItemKind.MOVIE)) == ["Heat", "Severance"]
    heat = next(m for m in _items(db, ItemKind.MOVIE) if m.title == "Heat")
    e1_source = _source_at(db, shows, e1.relative_to(shows).as_posix())
    db.put_progress("alice", _linked(db, e1_source)[0], 30.0, duration_s=60.0)

    as_series = _settings((shows, FolderType.SERIES), (movies, FolderType.MOVIES))
    reports = scan_all(db, as_series, full=True)

    shows_report = next(r for r in reports if r.folder_id == _folder(db, shows).id)
    assert shows_report.relinked == 3
    assert any("Heat.1995.mkv: no season or episode number" in e for e in shows_report.errors)
    # Movies left without a source are gone (their progress with them); Heat keeps its other copy.
    assert [m.id for m in _items(db, ItemKind.MOVIE)] == [heat.id]
    assert [s.rel_path for s in db.item_sources(heat.id)] == ["Heat (1995)/Heat.1995.720p.mkv"]
    (series,) = _items(db, ItemKind.SERIES)
    assert series.title == "Severance"
    (episode,) = [db.get_item(i) for i in _linked(db, e1_source)]
    assert episode is not None and (episode.kind, episode.episode_no) == (ItemKind.EPISODE, 1)
    assert db.get_progress("alice", episode.id) is None

    # Back to movies with an incremental scan: unchanged files are re-resolved too.
    reports = scan_all(db, as_movies)
    assert next(r for r in reports if r.folder_id == _folder(db, shows).id).relinked == 2
    assert _items(db, ItemKind.SERIES) == [] and db.children(series.id) == []
    assert sorted(m.title for m in _items(db, ItemKind.MOVIE)) == ["Heat", "Severance"]
    assert [item.kind for item in db.source_items(e1_source)] == [ItemKind.MOVIE]
    assert len(db.item_sources(heat.id)) == 2  # the Shows copy found its movie again


def test_changed_file_is_hashed_and_probed_again(db: LibraryDB, tmp_path: Path, calls: Calls) -> None:
    movies = tmp_path / "Movies"
    movie = _video(movies / "Heat.1995.mkv")
    settings = _settings((movies, FolderType.MOVIES))
    scan_all(db, settings)
    source_id = _source_at(db, movies, "Heat.1995.mkv")
    linked = _linked(db, source_id)
    calls.hashed.clear()
    calls.probed.clear()

    movie.write_bytes(b"a re-encode" * 500)
    (report,) = scan_all(db, settings)

    assert (report.changed, report.added) == (1, 0)
    assert (len(calls.hashed), len(calls.probed)) == (1, 1)
    source = db.get_source(source_id)
    assert source is not None and source.size == 5500
    assert _linked(db, source_id) == linked


def test_touched_file_is_hashed_but_not_probed(db: LibraryDB, tmp_path: Path, calls: Calls) -> None:
    movies = tmp_path / "Movies"
    movie = _video(movies / "Heat.1995.mkv")
    settings = _settings((movies, FolderType.MOVIES))
    scan_all(db, settings)
    calls.hashed.clear()
    calls.probed.clear()

    stat = movie.stat()
    os.utime(movie, (stat.st_atime, stat.st_mtime + 100))
    (report,) = scan_all(db, settings)

    assert report.changed == 1
    assert (len(calls.hashed), len(calls.probed)) == (1, 0)
    source = db.get_source(_source_at(db, movies, "Heat.1995.mkv"))
    assert source is not None and source.width == 1920  # probe kept


def test_full_scan_rereads_every_file(db: LibraryDB, library: tuple[Path, Path], calls: Calls) -> None:
    movies, _ = library
    settings = _settings((movies, FolderType.MOVIES))
    scan_all(db, settings)
    calls.hashed.clear()
    calls.probed.clear()

    (report,) = scan_all(db, settings, full=True)

    assert (report.changed, report.unchanged) == (2, 0)
    assert (len(calls.hashed), len(calls.probed)) == (2, 2)
    assert len(_items(db, ItemKind.MOVIE)) == 2


def test_file_that_vanishes_before_hashing_is_an_error(
    db: LibraryDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calls: Calls
) -> None:
    movies = tmp_path / "Movies"
    _video(movies / "Heat.1995.mkv")
    _video(movies / "Alien.1979.mkv")

    def flaky(path: Path, size: int) -> str:
        if path.name.startswith("Heat"):
            raise FileNotFoundError(2, "No such file or directory", str(path))
        return real_fingerprint(path, size)

    monkeypatch.setattr(scanner, "fingerprint", flaky)
    (report,) = scan_all(db, _settings((movies, FolderType.MOVIES)))

    assert report.added == 1
    assert len(report.errors) == 1 and "Heat.1995.mkv" in report.errors[0]
    assert [m.title for m in _items(db, ItemKind.MOVIE)] == ["Alien"]


def test_failed_probe_still_indexes_the_file(
    db: LibraryDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calls: Calls
) -> None:
    movies = tmp_path / "Movies"
    _video(movies / "Heat.1995.mkv")
    monkeypatch.setattr(scanner, "probe_source", lambda path: None)
    monkeypatch.setattr(scanner, "ffprobe_path", lambda: "/usr/bin/ffprobe")

    (report,) = scan_all(db, _settings((movies, FolderType.MOVIES)))

    assert report.added == 1
    assert len(report.errors) == 1 and "ffprobe could not read" in report.errors[0]
    source = db.get_source(_source_at(db, movies, "Heat.1995.mkv"))
    assert source is not None and source.duration_s is None


def test_progress_reports_walk_and_files(db: LibraryDB, library: tuple[Path, Path], calls: Calls) -> None:
    movies, _ = library
    seen: list[tuple[str, int, int]] = []
    scan_all(db, _settings((movies, FolderType.MOVIES)), progress=lambda *event: seen.append(event))

    assert ("walking", 2, 0) in seen
    assert [e for e in seen if e[0] == "probing"] == [("probing", 1, 2), ("probing", 2, 2)]


def test_sync_folders_upserts_config_and_keeps_unknown(db: LibraryDB, tmp_path: Path) -> None:
    stale = db.upsert_folder(tmp_path / "Old", FolderType.MOVIES)
    db.upsert_folder(tmp_path / "TV", FolderType.MOVIES)

    folders = sync_folders(db, _settings((tmp_path / "TV", FolderType.SERIES), (tmp_path / "New", FolderType.MOVIES)))

    assert {(f.path, f.type) for f in folders} == {
        (str(tmp_path / "New"), FolderType.MOVIES),
        (str(tmp_path / "Old"), FolderType.MOVIES),
        (str(tmp_path / "TV"), FolderType.SERIES),
    }
    assert db.get_folder(stale.id) is not None


def test_check_folders_online_flips_and_returns_changes(
    db: LibraryDB, library: tuple[Path, Path], calls: Calls
) -> None:
    movies, tv = library
    settings = _settings((movies, FolderType.MOVIES), (tv, FolderType.SERIES))
    scan_all(db, settings)
    assert check_folders_online(db) == []

    shutil.rmtree(tv)
    flipped = check_folders_online(db)

    assert [(f.path, f.online) for f in flipped] == [(str(tv), False)]
    assert {s.state for s in db.folder_sources(_folder(db, tv).id)} == {SourceState.OFFLINE}
    assert check_folders_online(db) == []


def test_volume_folder_is_offline_while_unmounted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    volumes = tmp_path / "Volumes"
    folder = volumes / "media" / "Movies"
    folder.mkdir(parents=True)
    monkeypatch.setattr(scanner, "VOLUMES_DIR", volumes)
    mounted: set[str] = set()
    monkeypatch.setattr(scanner.os.path, "ismount", lambda p: str(p) in mounted)

    assert not folder_is_online(folder)  # the empty mount point a lost volume leaves behind
    mounted.add(str(volumes / "media"))
    assert folder_is_online(folder)
    assert not folder_is_online(volumes / "other")
    assert folder_is_online(tmp_path)  # outside /Volumes: existing directory is enough


def test_offline_volume_scan_marks_sources_offline_not_missing(
    db: LibraryDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calls: Calls
) -> None:
    volumes = tmp_path / "Volumes"
    movies = volumes / "media" / "Movies"
    _video(movies / "Heat.1995.mkv")
    monkeypatch.setattr(scanner, "VOLUMES_DIR", volumes)
    mounted = {str(volumes / "media")}
    monkeypatch.setattr(scanner.os.path, "ismount", lambda p: str(p) in mounted)
    settings = _settings((movies, FolderType.MOVIES))
    scan_all(db, settings)

    mounted.clear()
    (report,) = scan_all(db, settings)

    assert report.online is False
    (source,) = db.folder_sources(_folder(db, movies).id)
    assert source.state is SourceState.OFFLINE and source.missing_since is None


def test_folder_of_a_show_with_season_folders_and_absolute_numbers(db: LibraryDB, tmp_path: Path, calls: Calls) -> None:
    tv = tmp_path / "Anime"
    _video(tv / "One Piece" / "One Piece - 1071.mkv")
    _video(tv / "Show" / "Season 00" / "Show.S00E01.mkv")

    (report,) = scan_all(db, _settings((tv, FolderType.SERIES)))

    assert report.errors == []
    series = {s.title: s for s in _items(db, ItemKind.SERIES)}
    (season,) = db.children(series["One Piece"].id)
    assert season.season_no == scanner.ABSOLUTE_SEASON
    assert [e.episode_no for e in db.children(season.id)] == [1071]
    (specials,) = db.children(series["Show"].id)
    assert (specials.season_no, specials.title) == (0, "Specials")


def test_bucketed_library_groups_by_show_and_movie_not_by_bucket(db: LibraryDB, tmp_path: Path, calls: Calls) -> None:
    movies = tmp_path / "MOVIES"
    tv = tmp_path / "SERIES"
    bond = movies / "0-9" / "007.James.Bond.Complete.Set.1962-2015.1080p.BluRay.x264-ETRG"
    _video(bond / "1.Dr. No.1962" / "DR.No.1962.1080p.BluRay.x264.AC3-Ozlem.mp4")
    _video(bond / "18.GoldenEye.1995" / "GoldenEye.1995.1080p.BluRay.x264.AAC-Ozlem.mp4")
    _video(movies / "A" / "Anaconda 2025 1080p WEB-DL HEVC x265 5.1 BONE.mkv")
    _video(movies / "A" / "._Anaconda 2025 1080p WEB-DL HEVC x265 5.1 BONE.mkv")  # AppleDouble
    venom = movies / "V" / "Venom.The.Last.Dance.2024.1080p.WEB.h264-ETHEL"
    _video(venom / "Venom.The.Last.Dance.2024.1080p.WEB.h264-ETHEL.mkv")
    (venom / "Venom.The.Last.Dance.2024.1080p.WEB.h264-ETHEL.mkv.nfo").write_bytes(
        b"\xdb\xdb GRP \xdb\xdb\r\n[ Imdb URL ] ..... https://www.imdb.com/title/tt16366836/\r\n"
    )
    _video(tv / "F" / "Fallout 2024" / "Fallout.2024.S02E03.1080p.x265-ELiTE.mkv")
    _video(tv / "F" / "Fallout 2024" / "fallout.2024.s02e04.multi.1080p.web.h264-higgsboson.mkv")
    _video(tv / "F" / "Futurama" / "Season 13" / "Futurama.S13E01.mkv")
    _write_nfo(tv / "F" / "tvshow.nfo", '<tvshow><title>Bucket</title><uniqueid type="tvdb">1</uniqueid></tvshow>')
    _video(tv / "A" / "A Knight of the Seven Kingdoms" / "A.Knight.of.the.Seven.Kingdoms.S01E02.1080p.mkv")
    settings = _settings((movies, FolderType.MOVIES), (tv, FolderType.SERIES))

    reports = scan_all(db, settings)

    assert [r.errors for r in reports] == [[], []]
    films = {(m.title, m.year): m for m in _items(db, ItemKind.MOVIE)}
    assert set(films) == {("DR No", 1962), ("GoldenEye", 1995), ("Anaconda", 2025), ("Venom The Last Dance", 2024)}
    venom_item = films[("Venom The Last Dance", 2024)]
    assert (venom_item.imdb_id, venom_item.match_state) == ("tt16366836", MatchState.NFO)
    shows = {s.title: s for s in _items(db, ItemKind.SERIES)}
    assert set(shows) == {"Fallout 2024", "Futurama", "A Knight of the Seven Kingdoms"}
    assert all(s.tvdb_id is None for s in shows.values())  # the bucket's tvshow.nfo pins nothing
    (season,) = db.children(shows["Fallout 2024"].id)
    assert [e.episode_no for e in db.children(season.id)] == [3, 4]

    calls.hashed.clear()
    calls.probed.clear()
    scan_all(db, settings)
    assert (calls.hashed, calls.probed) == ([], [])


def test_probe_source_reads_a_real_clip(tmp_path: Path) -> None:
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        pytest.skip("ffmpeg not on PATH")
    clip = tmp_path / "clip.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=160x90:rate=10:duration=1",
            "-f",
            "lavfi",
            "-i",
            "sine=duration=1",
            "-c:v",
            "mpeg4",
            "-c:a",
            "mp2",
            "-shortest",
            str(clip),
        ],
        check=True,
    )
    (tmp_path / "clip.en.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n", encoding="utf-8")

    probe = scanner.probe_source(clip)

    assert probe is not None
    assert (probe.width, probe.height, probe.video_codec, probe.audio_codecs) == (160, 90, "mpeg4", ["mp2"])
    assert probe.duration_s is not None and 0.5 < probe.duration_s < 2
    assert probe.subtitles == [{"lang": "en", "format": "srt", "embedded": False}]
    broken = tmp_path / "broken.mkv"
    broken.write_bytes(b"\x00not a video" * 100)
    assert scanner.probe_source(broken) is None
