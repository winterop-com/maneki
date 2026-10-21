"""Kodi `.nfo` reading (ids, fields, broken and hostile files) and local art discovery."""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

import pytest

from maneki.video.library import nfo
from maneki.video.library.nfo import (
    LocalArt,
    NfoData,
    find_episode_nfo,
    find_local_art,
    find_movie_nfo,
    find_tvshow_nfo,
    read_episode_nfo,
    read_episode_nfos,
    read_movie_nfo,
    read_tvshow_nfo,
)

FIXTURES = Path(__file__).parent / "fixtures" / "video_library"


@pytest.fixture(autouse=True)
def _fresh_warnings() -> None:
    nfo._warned.clear()


def test_movie_nfo_full() -> None:
    data = read_movie_nfo(FIXTURES / "movie.nfo")
    assert data is not None
    assert data.plot is not None and data.plot.startswith("Set in the 22nd century")
    assert data.model_copy(update={"plot": None}) == NfoData(
        title="The Matrix",
        original_title="The Matrix",
        year=1999,
        tmdb_id=603,
        imdb_id="tt0133093",
        genres=["Action", "Science Fiction"],
        rating=8.2,
    )


def test_movie_nfo_legacy_tags() -> None:
    data = read_movie_nfo(FIXTURES / "movie_legacy.nfo")
    assert data is not None
    assert (data.title, data.year, data.tmdb_id, data.imdb_id, data.tvdb_id) == ("Heat", 1995, 949, "tt0113277", None)
    assert data.genres == ["Action", "Crime", "Drama"]
    assert data.rating == 8.3


def test_movie_nfo_xml_followed_by_url() -> None:
    data = read_movie_nfo(FIXTURES / "movie_hybrid.nfo")
    assert data is not None
    assert (data.title, data.year, data.tmdb_id) == ("Heat", 1995, 949)


@pytest.mark.parametrize(
    ("name", "tmdb_id", "imdb_id"),
    [("movie_url_tmdb.nfo", 603, None), ("movie_url_imdb.nfo", None, "tt0133093")],
)
def test_movie_nfo_url_only(name: str, tmdb_id: int | None, imdb_id: str | None) -> None:
    assert read_movie_nfo(FIXTURES / name) == NfoData(tmdb_id=tmdb_id, imdb_id=imdb_id)


def test_numeric_legacy_id_is_tmdb_for_movies_and_tvdb_for_shows(tmp_path: Path) -> None:
    movie = tmp_path / "movie.nfo"
    movie.write_text("<movie><title>Alien</title><id>348</id></movie>")
    show = tmp_path / "tvshow.nfo"
    show.write_text("<tvshow><title>Lost</title><id>73739</id></tvshow>")
    assert read_movie_nfo(movie) == NfoData(title="Alien", tmdb_id=348)
    assert read_tvshow_nfo(show) == NfoData(title="Lost", tvdb_id=73739)


def test_uniqueid_wins_over_legacy_tags(tmp_path: Path) -> None:
    path = tmp_path / "movie.nfo"
    path.write_text(
        '<movie><uniqueid type="tmdb">603</uniqueid><tmdbid>999</tmdbid><id>tt0000001</id>'
        '<uniqueid type="imdb">tt0133093</uniqueid></movie>'
    )
    data = read_movie_nfo(path)
    assert data is not None
    assert (data.tmdb_id, data.imdb_id) == (603, "tt0133093")


def test_invalid_ids_are_dropped(tmp_path: Path) -> None:
    path = tmp_path / "movie.nfo"
    path.write_text('<movie><uniqueid type="tmdb">abc</uniqueid><uniqueid type="imdb">123</uniqueid><id>0</id></movie>')
    assert read_movie_nfo(path) == NfoData()


def test_tvshow_nfo_full() -> None:
    data = read_tvshow_nfo(FIXTURES / "tvshow.nfo")
    assert data is not None
    assert (data.title, data.year, data.tvdb_id, data.tmdb_id, data.imdb_id) == (
        "Friends",
        1994,
        79168,
        1668,
        "tt0108778",
    )
    assert (data.season, data.episode) == (None, None)
    assert data.genres == ["Comedy", "Romance"]
    assert data.rating == 8.9


def test_tvshow_nfo_legacy_episodeguide_url() -> None:
    data = read_tvshow_nfo(FIXTURES / "tvshow_legacy.nfo")
    assert data is not None
    assert (data.title, data.year, data.tvdb_id) == ("The Wire", 2002, 79126)
    assert data.genres == ["Crime", "Drama"]


def test_tvshow_nfo_legacy_id_and_imdbid() -> None:
    assert read_tvshow_nfo(FIXTURES / "tvshow_legacy_id.nfo") == NfoData(
        title="The Wire", tvdb_id=79126, imdb_id="tt0306414"
    )


def test_tvshow_nfo_url_only() -> None:
    assert read_tvshow_nfo(FIXTURES / "tvshow_url_tvdb.nfo") == NfoData(tvdb_id=79168)


def test_episode_nfo() -> None:
    data = read_episode_nfo(FIXTURES / "episode.nfo")
    assert data is not None
    assert (data.title, data.season, data.episode, data.year) == ("The One Where Monica Gets a Roommate", 1, 1, 1994)
    assert (data.tvdb_id, data.imdb_id, data.rating) == (303821, "tt0583459", 8.3)


def test_episode_nfo_multi_episode_file() -> None:
    both = read_episode_nfos(FIXTURES / "episode_multi.nfo")
    assert [(e.season, e.episode, e.title) for e in both] == [
        (1, 3, "The One with the Thumb"),
        (1, 4, "The One with George Stephanopoulos"),
    ]
    assert read_episode_nfo(FIXTURES / "episode_multi.nfo") == both[0]


def test_episode_nfo_special_and_legacy_id() -> None:
    assert read_episode_nfo(FIXTURES / "episode_specials.nfo") == NfoData(
        title="The One with the Reunion", season=0, episode=3, tvdb_id=8234721
    )


def test_episode_nfo_url_only() -> None:
    assert read_episode_nfo(FIXTURES / "episode_url_tvdb.nfo") == NfoData(tvdb_id=303821)


def test_url_for_another_kind_does_not_pin(tmp_path: Path) -> None:
    path = tmp_path / "movie.nfo"
    path.write_text("https://www.themoviedb.org/tv/1668-friends\n")
    assert read_movie_nfo(path) is None


def test_broken_xml_is_none_and_logs_once(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="maneki.video.library.nfo"):
        assert read_movie_nfo(FIXTURES / "movie_broken.nfo") is None
        assert read_movie_nfo(FIXTURES / "movie_broken.nfo") is None
    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == 1
    assert "movie_broken.nfo" in messages[0] and "broken XML" in messages[0]


def test_missing_close_tag_is_broken(tmp_path: Path) -> None:
    path = tmp_path / "movie.nfo"
    path.write_text("<movie><title>Cut off")
    assert read_movie_nfo(path) is None


def test_entity_declarations_are_refused() -> None:
    assert read_movie_nfo(FIXTURES / "movie_entities.nfo") is None


def test_oversized_file_is_skipped(tmp_path: Path) -> None:
    path = tmp_path / "movie.nfo"
    path.write_text("<movie><title>Big</title><plot>" + "x" * nfo.MAX_NFO_BYTES + "</plot></movie>")
    assert read_movie_nfo(path) is None


def test_wrong_kind_and_missing_files_are_none(tmp_path: Path) -> None:
    assert read_movie_nfo(FIXTURES / "tvshow.nfo") is None
    assert read_tvshow_nfo(FIXTURES / "movie.nfo") is None
    assert read_movie_nfo(tmp_path / "nope.nfo") is None
    empty = tmp_path / "empty.nfo"
    empty.write_text("")
    assert read_movie_nfo(empty) is None


def test_declared_legacy_encoding(tmp_path: Path) -> None:
    path = tmp_path / "movie.nfo"
    xml = '<?xml version="1.0" encoding="ISO-8859-1"?>\n<movie><title>Amélie</title></movie>'
    path.write_bytes(xml.encode("latin-1"))
    data = read_movie_nfo(path)
    assert data is not None and data.title == "Amélie"


def test_utf8_bom(tmp_path: Path) -> None:
    path = tmp_path / "movie.nfo"
    path.write_bytes(b"\xef\xbb\xbf<movie><title>Am\xc3\xa9lie</title></movie>")
    data = read_movie_nfo(path)
    assert data is not None and data.title == "Amélie"


# --- locating .nfo files ----------------------------------------------------


def test_find_movie_nfo_prefers_name_nfo(tmp_path: Path) -> None:
    folder = tmp_path / "Heat (1995)"
    folder.mkdir()
    media = folder / "Heat (1995).mkv"
    media.touch()
    (folder / "MOVIE.NFO").touch()
    assert find_movie_nfo(media) == folder / "MOVIE.NFO"
    (folder / "Heat (1995).NFO").touch()
    assert find_movie_nfo(media) == folder / "Heat (1995).NFO"


def test_find_movie_nfo_scene_release_sidecar(tmp_path: Path) -> None:
    folder = tmp_path / "MOVIES" / "V" / "Venom.The.Last.Dance.2024.1080p.WEB.h264-ETHEL"
    folder.mkdir(parents=True)
    media = folder / "Venom.The.Last.Dance.2024.1080p.WEB.h264-ETHEL.mkv"
    media.touch()
    shutil.copy(FIXTURES / "movie_scene.nfo", folder / f"{media.name}.nfo")
    found = find_movie_nfo(media)
    assert found == folder / f"{media.name}.nfo"
    data = read_movie_nfo(folder / f"{media.name}.nfo")
    assert data is not None and data.imdb_id == "tt16366836"
    (folder / f"{media.stem}.nfo").touch()
    assert find_movie_nfo(media) == folder / f"{media.stem}.nfo"


def test_find_movie_nfo_ignores_movie_nfo_in_a_bucket_folder(tmp_path: Path) -> None:
    bucket = tmp_path / "MOVIES" / "A"
    media = bucket / "Anaconda 2025 1080p WEB-DL.mkv"
    bucket.mkdir(parents=True)
    media.touch()
    (bucket / "movie.nfo").touch()
    assert find_movie_nfo(media) is None


def test_find_episode_and_tvshow_nfo(tmp_path: Path) -> None:
    root = tmp_path / "TV"
    season = root / "Friends" / "Season 01"
    season.mkdir(parents=True)
    media = season / "Friends.S01E01.mkv"
    media.touch()
    assert find_episode_nfo(media) is None
    assert find_tvshow_nfo(media, root) is None
    shutil.copy(FIXTURES / "episode.nfo", season / "Friends.S01E01.nfo")
    shutil.copy(FIXTURES / "tvshow.nfo", root / "Friends" / "tvshow.nfo")
    episode_nfo = find_episode_nfo(media)
    show_nfo = find_tvshow_nfo(media, root)
    assert episode_nfo is not None and show_nfo is not None
    assert read_episode_nfo(episode_nfo) is not None
    tvshow = read_tvshow_nfo(show_nfo)
    assert tvshow is not None and tvshow.tvdb_id == 79168


def test_find_tvshow_nfo_never_leaves_the_library_folder(tmp_path: Path) -> None:
    (tmp_path / "tvshow.nfo").touch()
    root = tmp_path / "TV"
    media = root / "Show" / "Show.S01E01.mkv"
    media.parent.mkdir(parents=True)
    media.touch()
    assert find_tvshow_nfo(media, root) is None


def test_find_tvshow_nfo_stops_at_the_series_folder_under_a_bucket(tmp_path: Path) -> None:
    root = tmp_path / "SERIES"
    show = root / "F" / "Fallout 2024"
    media = show / "Season 2" / "Fallout.2024.S02E03.mkv"
    media.parent.mkdir(parents=True)
    media.touch()
    (root / "F" / "tvshow.nfo").touch()
    (root / "tvshow.nfo").touch()
    assert find_tvshow_nfo(media, root) is None
    (show / "tvshow.nfo").touch()
    assert find_tvshow_nfo(media, root) == show / "tvshow.nfo"
    loose = root / "F" / "Frasier.2023.S02E01.mkv"
    loose.touch()
    assert find_tvshow_nfo(loose, root) == root / "F" / "tvshow.nfo"


# --- local art --------------------------------------------------------------


def _touch(*paths: Path) -> None:
    for p in paths:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.touch()


def test_movie_art_name_specific_beats_generic(tmp_path: Path) -> None:
    folder = tmp_path / "Movies" / "Heat (1995)"
    media = folder / "Heat (1995).mkv"
    _touch(media, folder / "Poster.JPG", folder / "fanart.png", folder / "Heat (1995)-thumb.jpg")
    assert find_local_art(media, "movie", tmp_path / "Movies") == LocalArt(
        poster=folder / "Poster.JPG", fanart=folder / "fanart.png", thumb=folder / "Heat (1995)-thumb.jpg"
    )
    _touch(folder / "Heat (1995)-poster.png", folder / "heat (1995)-FANART.jpg")
    art = find_local_art(media, "movie", tmp_path / "Movies")
    assert (art.poster, art.fanart) == (folder / "Heat (1995)-poster.png", folder / "heat (1995)-FANART.jpg")


def test_movie_art_folder_jpg(tmp_path: Path) -> None:
    media = tmp_path / "Alien (1979)" / "movie.mkv"
    _touch(media, tmp_path / "Alien (1979)" / "folder.jpg")
    assert find_local_art(media, "movie").poster == tmp_path / "Alien (1979)" / "folder.jpg"


def test_movie_art_generic_names_ignored_in_flat_library_folder(tmp_path: Path) -> None:
    media = tmp_path / "Heat.1995.mkv"
    _touch(media, tmp_path / "poster.jpg", tmp_path / "fanart.jpg", tmp_path / "Heat.1995-poster.jpg")
    assert find_local_art(media, "movie", tmp_path) == LocalArt(poster=tmp_path / "Heat.1995-poster.jpg")


def test_movie_art_release_jpg_with_the_video_stem(tmp_path: Path) -> None:
    root = tmp_path / "MOVIES"
    folder = root / "B" / "Ballerina 2025 1080p AMZN WEB-DL DDP5 1 Atmos H 264-BYNDR"
    media = folder / f"{folder.name}.mkv"
    _touch(media, folder / f"{folder.name}.jpg", folder / "www.YTS.MX.jpg")
    assert find_local_art(media, "movie", root) == LocalArt(poster=folder / f"{folder.name}.jpg")
    _touch(folder / "poster.png")
    assert find_local_art(media, "movie", root).poster == folder / "poster.png"


def test_movie_art_generic_names_ignored_in_a_bucket_folder(tmp_path: Path) -> None:
    bucket = tmp_path / "MOVIES" / "0-9"
    media = bucket / "28.Years.Later.2025.mkv"
    _touch(media, bucket / "poster.jpg", bucket / "fanart.jpg", bucket / "28.Years.Later.2025.png")
    assert find_local_art(media, "movie", tmp_path / "MOVIES") == LocalArt(poster=bucket / "28.Years.Later.2025.png")


def test_series_art_with_season_posters(tmp_path: Path) -> None:
    show = tmp_path / "Friends"
    _touch(
        show / "poster.jpg",
        show / "fanart.jpg",
        show / "season01-poster.jpg",
        show / "Season02-Poster.PNG",
        show / "season-specials-poster.jpg",
        show / "Season 03" / "folder.jpg",
        show / "Season 02" / "poster.jpg",
        show / "Season 01" / "Friends.S01E01.mkv",
    )
    art = find_local_art(show, "series")
    assert art == LocalArt(
        poster=show / "poster.jpg",
        fanart=show / "fanart.jpg",
        season_posters={
            0: show / "season-specials-poster.jpg",
            1: show / "season01-poster.jpg",
            2: show / "Season02-Poster.PNG",
            3: show / "Season 03" / "folder.jpg",
        },
    )


def test_episode_thumb(tmp_path: Path) -> None:
    media = tmp_path / "Season 01" / "Friends.S01E01.mkv"
    _touch(media, tmp_path / "Season 01" / "Friends.S01E01.jpg")
    assert find_local_art(media, "episode") == LocalArt(thumb=tmp_path / "Season 01" / "Friends.S01E01.jpg")
    _touch(tmp_path / "Season 01" / "Friends.S01E01-thumb.jpg")
    assert find_local_art(media, "episode").thumb == tmp_path / "Season 01" / "Friends.S01E01-thumb.jpg"


def test_art_in_missing_folder_is_empty(tmp_path: Path) -> None:
    assert find_local_art(tmp_path / "gone" / "x.mkv", "movie") == LocalArt()
    assert find_local_art(tmp_path / "gone", "series") == LocalArt()
