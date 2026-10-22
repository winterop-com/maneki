"""Library matching and enrichment against recorded TMDB/TVDB answers on a mock transport."""

from __future__ import annotations

import io
import json
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from PIL import Image

from maneki.video.library import db as db_mod
from maneki.video.library import metadata
from maneki.video.library.artwork import artwork_key, artwork_path
from maneki.video.library.config import LibrarySettings, artwork_dir
from maneki.video.library.db import LibraryDB
from maneki.video.library.metadata import MatchError, apply_match, clear_match, enrich_pending, search_candidates
from maneki.video.library.models import CreditRole, FolderType, Item, ItemKind, LibraryFolder, MatchState
from maneki.video.library.parse import parse_episode, parse_movie

FIXTURES = Path(__file__).parent / "fixtures" / "video_library" / "providers"
MATRIX_POSTER = "https://image.tmdb.org/t/p/w780/f89U3ADr1oiB1s9GkdPOEpXUk5H.jpg"
MATRIX_BACKDROP = "https://image.tmdb.org/t/p/w1280/ncEsesgOJDNrTUED89hYbA117wo.jpg"


def _fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


def _png(color: str = "red") -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (40, 60), color).save(buffer, format="PNG")
    return buffer.getvalue()


class FakeProviders:
    """TMDB, TVDB and both image hosts behind one mock transport; logs every request by host and path."""

    TMDB = {
        "/3/configuration": "tmdb_configuration.json",
        "/3/search/movie": "tmdb_search_movie.json",
        "/3/movie/603": "tmdb_movie_603.json",
        "/3/find/tt0133093": "tmdb_find_imdb.json",
    }
    TVDB = {
        "/v4/search": "tvdb_search_series.json",
        "/v4/series/81189/extended": "tvdb_series_81189_extended.json",
    }

    def __init__(self) -> None:
        self.requests: list[str] = []
        self.online = {"tmdb": True, "tvdb": True}
        self.tmdb_status: int | None = None  # forced status for every TMDB API call
        self.broken_images: set[str] = set()
        # Per-test TMDB answers: search results by query, movie records by id (else the fixture files).
        self.tmdb_search: dict[str, list[dict[str, Any]]] | None = None
        self.tmdb_movies: dict[int, dict[str, Any]] = {}
        self.search_queries: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        self.requests.append(f"{host}{path}")
        if host == "api.themoviedb.org":
            if self.tmdb_status is not None:
                return httpx.Response(self.tmdb_status, json=_fixture("tmdb_401.json"))
            if path == "/3/search/movie":
                self.search_queries.append(request.url.params["query"])
                if self.tmdb_search is not None:
                    return httpx.Response(200, json={"results": self.tmdb_search.get(request.url.params["query"], [])})
            movie_id = path.removeprefix("/3/movie/")
            if movie_id.isdigit() and int(movie_id) in self.tmdb_movies:
                return httpx.Response(200, json=self.tmdb_movies[int(movie_id)])
            name = self.TMDB.get(path)
            if name is None:
                return httpx.Response(404, json=_fixture("tmdb_404.json"))
            return httpx.Response(200, json=_fixture(name))
        if host == "api4.thetvdb.com":
            if path == "/v4/login":
                return httpx.Response(200, json={"status": "success", "data": {"token": "token-1"}})
            if path == "/v4/series/81189/episodes/default":
                return httpx.Response(200, json=_fixture(f"tvdb_episodes_81189_page{request.url.params['page']}.json"))
            name = self.TVDB.get(path)
            if name is None:
                return httpx.Response(404, json={"status": "failure", "message": "NotFoundException", "data": None})
            return httpx.Response(200, json=_fixture(name))
        if str(request.url) in self.broken_images:
            return httpx.Response(500)
        return httpx.Response(200, content=_png(), headers={"Content-Type": "image/png"})

    def api_calls(self, host: str) -> list[str]:
        return [r for r in self.requests if r.startswith(host) and not r.endswith(("/configuration", "/login"))]


@pytest.fixture
def providers(monkeypatch: pytest.MonkeyPatch) -> FakeProviders:
    from maneki import throttled_http
    from maneki.video.library.providers import tmdb, tvdb

    fake = FakeProviders()
    monkeypatch.setattr(tmdb, "MIN_INTERVAL", 0.0)
    monkeypatch.setattr(tvdb, "MIN_INTERVAL", 0.0)
    monkeypatch.setattr(tvdb, "_tokens", {})
    monkeypatch.setattr(throttled_http, "RATE_LIMIT_SECONDS", 0.0)
    monkeypatch.setattr(throttled_http, "RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    monkeypatch.setattr(throttled_http, "_throttles", {})
    monkeypatch.setattr(throttled_http, "_exhausted_ladders", {})
    monkeypatch.setattr(metadata, "_http_client", lambda: httpx.Client(transport=httpx.MockTransport(fake.handler)))
    monkeypatch.setattr(tmdb, "is_online", lambda: fake.online["tmdb"])
    monkeypatch.setattr(tvdb, "is_online", lambda: fake.online["tvdb"])
    return fake


@pytest.fixture
def settings(tmp_path: Path) -> LibrarySettings:
    return LibrarySettings(tmdb_api_key="tmdb-key", tvdb_api_key="tvdb-key", data_dir=tmp_path / "data")


@pytest.fixture
def db(tmp_path: Path) -> Iterator[LibraryDB]:
    lib = LibraryDB(tmp_path / "data" / "library.db")
    yield lib
    lib.close()


@pytest.fixture
def movies(db: LibraryDB, tmp_path: Path) -> LibraryFolder:
    (tmp_path / "Movies").mkdir()
    return db.upsert_folder(tmp_path / "Movies", FolderType.MOVIES)


@pytest.fixture
def tv(db: LibraryDB, tmp_path: Path) -> LibraryFolder:
    (tmp_path / "TV").mkdir()
    return db.upsert_folder(tmp_path / "TV", FolderType.SERIES)


def _file(folder: LibraryFolder, rel: str) -> Path:
    path = Path(folder.path) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"video")
    return path


def _add_movie(db: LibraryDB, folder: LibraryFolder, rel: str, *, title: str | None = None, **pin: Any) -> Item:
    """What the scanner does for a movie file: parse, item by fallback key (or pinned id), link the source."""
    path = _file(folder, rel)
    parsed = parse_movie(path, Path(folder.path))
    source = db.insert_source(folder.id, rel, size=5, mtime=1.0, fingerprint=f"5:{folder.id}:{rel}")
    item, _ = db.get_or_create_movie(
        title=title or parsed.title, year=parsed.year, fallback_key=parsed.fallback_key(), **pin
    )
    db.link_source(item.id, source.id)
    return _get(db, item.id)


def _add_episode(db: LibraryDB, folder: LibraryFolder, rel: str) -> Item:
    path = _file(folder, rel)
    parsed = parse_episode(path, Path(folder.path))
    assert parsed is not None and parsed.season is not None
    source = db.insert_source(folder.id, rel, size=5, mtime=1.0, fingerprint=f"5:{folder.id}:{rel}")
    series, _ = db.get_or_create_series(title=parsed.series_title, year=parsed.year, fallback_key=parsed.series_key())
    season, _ = db.get_or_create_season(series.id, parsed.season)
    episode, _ = db.get_or_create_episode(
        season.id, parsed.episodes[0], title=parsed.episode_title, fallback_key=parsed.episode_keys()[0]
    )
    db.link_source(episode.id, source.id)
    return _get(db, episode.id)


def _get(db: LibraryDB, item_id: int) -> Item:
    item = db.get_item(item_id)
    assert item is not None
    return item


def _art_exists(settings: LibrarySettings, key: str | None) -> bool:
    return key is not None and all(artwork_path(artwork_dir(settings), key, s).is_file() for s in ("grid", "detail"))


# -- movies ---------------------------------------------------------------------


def test_movie_search_matches_with_metadata_credits_artwork_and_search_text(
    db: LibraryDB, movies: LibraryFolder, settings: LibrarySettings, providers: FakeProviders
) -> None:
    item = _add_movie(db, movies, "The Matrix (1999)/The.Matrix.1999.1080p.mkv")
    phases: list[tuple[str, int, int]] = []

    report = enrich_pending(db, settings, progress=lambda *p: phases.append(p))

    movie = _get(db, item.id)
    assert (movie.title, movie.year, movie.tmdb_id, movie.imdb_id) == ("The Matrix", 1999, 603, "tt0133093")
    assert movie.match_state is MatchState.MATCHED
    assert movie.genres == ["Action", "Science Fiction"] and movie.runtime_s == 136 * 60
    assert movie.overview and movie.metadata_at is not None
    assert (movie.poster, movie.backdrop) == (artwork_key(MATRIX_POSTER), artwork_key(MATRIX_BACKDROP))
    assert _art_exists(settings, movie.poster) and _art_exists(settings, movie.backdrop)
    credits = db.item_credits(item.id)
    assert [c.person for c in credits if c.role is CreditRole.CAST][:2] == ["Keanu Reeves", "Laurence Fishburne"]
    assert {c.role for c in credits} >= {CreditRole.CAST, CreditRole.DIRECTOR}
    assert all(c.profile is None for c in credits)  # cast photos are not downloaded
    assert [r.item.id for r in db.search("fishburne").movies] == [item.id]
    assert (report.matched, report.unmatched, report.failed, report.artwork) == (1, 0, 0, 2)
    assert [p for p in phases if p[0] == "matching"][-1] == ("matching", 1, 1)
    assert phases[-1] == ("artwork", 2, 2)
    assert [p[0] for p in phases].index("artwork") > max(i for i, p in enumerate(phases) if p[0] == "matching")


@pytest.mark.parametrize(
    ("title", "rel", "accepted"),
    [
        ("Matrix, The", "a/Matrix.The.1999.mkv", True),
        ("Matrix", "b/Matrix.2000.mkv", True),  # leading article dropped, year within one
        ("The Matrix", "c/The.Matrix.2001.mkv", False),  # two years off
        ("The Matrix Revisited", "d/The.Matrix.Revisited.1999.mkv", False),  # top hit has another title
    ],
)
def test_search_accepts_top_candidate_only_on_title_and_year(
    db: LibraryDB,
    movies: LibraryFolder,
    settings: LibrarySettings,
    providers: FakeProviders,
    title: str,
    rel: str,
    accepted: bool,
) -> None:
    item = _add_movie(db, movies, rel, title=title)

    report = enrich_pending(db, settings)

    movie = _get(db, item.id)
    assert (movie.tmdb_id == 603) is accepted
    assert movie.match_state is (MatchState.MATCHED if accepted else MatchState.UNMATCHED)
    assert (report.matched, report.unmatched) == ((1, 0) if accepted else (0, 1))
    if not accepted:
        assert movie.title == title and movie.overview is None


def test_unmatched_title_is_not_searched_again_until_the_retry_interval(
    db: LibraryDB,
    movies: LibraryFolder,
    settings: LibrarySettings,
    providers: FakeProviders,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_movie(db, movies, "Home Video (2003)/home.video.2003.mkv")
    enrich_pending(db, settings)
    searches = len(providers.api_calls("api.themoviedb.org/3/search"))
    assert searches == 1

    assert enrich_pending(db, settings).unmatched == 0
    assert len(providers.api_calls("api.themoviedb.org/3/search")) == 1

    monkeypatch.setattr(metadata, "RETRY_UNMATCHED_S", -1.0)
    assert enrich_pending(db, settings).unmatched == 1
    assert len(providers.api_calls("api.themoviedb.org/3/search")) == 2


def _hit(tmdb_id: int, title: str, release_date: str) -> dict[str, Any]:
    """A `/search/movie` result as TMDB sends it."""
    return {"id": tmdb_id, "title": title, "original_title": title, "release_date": release_date}


def _record(
    tmdb_id: int, title: str, release_date: str, *alternatives: str, original: str | None = None
) -> dict[str, Any]:
    """A `/movie/{id}` answer with its alternative titles."""
    return {
        "id": tmdb_id,
        "title": title,
        "original_title": original or title,
        "release_date": release_date,
        "alternative_titles": {"titles": [{"iso_3166_1": "US", "title": t, "type": ""} for t in alternatives]},
    }


@pytest.mark.parametrize(
    ("rel", "query", "tmdb_title"),
    [
        ("D/Dont Tell Larry 2025 1080p WEB-DL HEVC x265 BONE.mkv", "Dont Tell Larry", "Don't Tell Larry"),
        (
            "S/Salems.Lot.2024.1080p.AMZN.WEBRip.1400MB.DD5.1.x264-GalaxyRG[TGx]/Salems.Lot.2024.1080p.AMZN.WEBRip.mkv",
            "Salems Lot",
            "Salem\u2019s Lot",
        ),
        (
            "N/Now You See Me Now You Dont (2025) [1080p] [WEBRip] [5.1] [YTS.LT]/"
            "Now.You.See.Me.Now.You.Dont.2025.1080p.WEBRip.x264.AAC5.1-[YTS.LT].mp4",
            "Now You See Me Now You Dont",
            "Now You See Me: Now You Don't",
        ),
    ],
)
def test_scene_names_without_apostrophes_match(
    db: LibraryDB,
    movies: LibraryFolder,
    settings: LibrarySettings,
    providers: FakeProviders,
    rel: str,
    query: str,
    tmdb_title: str,
) -> None:
    item = _add_movie(db, movies, rel)
    providers.tmdb_search = {query: [_hit(1111011, tmdb_title, "2025-03-21")]}
    providers.tmdb_movies = {1111011: _record(1111011, tmdb_title, "2025-03-21")}

    enrich_pending(db, settings)

    movie = _get(db, item.id)
    assert (movie.tmdb_id, movie.title, movie.match_state) == (1111011, tmdb_title, MatchState.MATCHED)


def test_apostrophes_never_make_other_titles_equal(
    db: LibraryDB, movies: LibraryFolder, settings: LibrarySettings, providers: FakeProviders
) -> None:
    item = _add_movie(db, movies, "D/Dont Tell Larry 2025 1080p WEB-DL HEVC x265 BONE.mkv")
    providers.tmdb_search = {"Dont Tell Larry": [_hit(7, "Don't Tell Harry", "2025-03-21")]}
    providers.tmdb_movies = {7: _record(7, "Don't Tell Harry", "2025-03-21")}

    assert enrich_pending(db, settings).unmatched == 1
    assert _get(db, item.id).tmdb_id is None


@pytest.mark.parametrize(
    ("rel", "query", "tmdb_title", "alternative"),
    [
        (
            "T/The Brothers Grimsby 2016 1080p BluRay x264 DTS-JYK/"
            "The Brothers Grimsby 2016 1080p BluRay x264 DTS-JYK.mkv",
            "The Brothers Grimsby",
            "Grimsby",
            "The Brothers Grimsby",
        ),
        ("X/X-Men 2 (2003) [1080p]/X-Men.2.2003.1080p.BrRip.x264.YIFY.mp4", "X-Men 2", "X2", "X-Men 2"),
        (
            "R/Ready.Or.Not.2.Here.I.Come.2026.1080p.WEBRip.Line.Audio.H264-DJT.mkv",
            "Ready Or Not 2 Here I Come",
            "Ready or Not: Here I Come",
            "Ready or Not 2 - Here I Come",
        ),
    ],
)
def test_movie_matches_on_a_tmdb_alternative_title(
    db: LibraryDB,
    movies: LibraryFolder,
    settings: LibrarySettings,
    providers: FakeProviders,
    rel: str,
    query: str,
    tmdb_title: str,
    alternative: str,
) -> None:
    item = _add_movie(db, movies, rel)
    year = str(item.year)
    providers.tmdb_search = {query: [_hit(267193, tmdb_title, f"{year}-02-24")]}
    providers.tmdb_movies = {
        267193: _record(267193, tmdb_title, f"{year}-02-24", "Agente contrainteligente", alternative)
    }

    enrich_pending(db, settings)

    movie = _get(db, item.id)
    assert (movie.tmdb_id, movie.title, movie.match_state) == (267193, tmdb_title, MatchState.MATCHED)


def test_search_skips_older_films_ranked_first_by_a_re_release_year(
    db: LibraryDB, movies: LibraryFolder, settings: LibrarySettings, providers: FakeProviders
) -> None:
    # TMDB's `year=2026` filter also matches a 2026 re-release of the 1999 and 2017 films.
    item = _add_movie(db, movies, "T/The Mummy 2026 1080p WEB HEVC x265-RMTeam.mkv")
    providers.tmdb_search = {
        "The Mummy": [
            _hit(564, "The Mummy", "1999-05-06"),
            _hit(282035, "The Mummy", "2017-06-06"),
            _hit(1304313, "Lee Cronin's The Mummy", "2026-04-15"),
            _hit(1662599, "The Mummy", "2026-04-03"),
        ]
    }
    providers.tmdb_movies = {
        1304313: _record(1304313, "Lee Cronin's The Mummy", "2026-04-15", "The Mummy", "La momie"),
    }

    enrich_pending(db, settings)

    movie = _get(db, item.id)
    assert (movie.tmdb_id, movie.title, movie.year) == (1304313, "Lee Cronin's The Mummy", 2026)
    assert providers.api_calls("api.themoviedb.org/3/movie") == ["api.themoviedb.org/3/movie/1304313"]


def test_search_looks_past_a_making_of_ranked_above_the_film(
    db: LibraryDB, movies: LibraryFolder, settings: LibrarySettings, providers: FakeProviders
) -> None:
    item = _add_movie(db, movies, "X/X-Men 2 (2003) [1080p]/X-Men.2.2003.1080p.BrRip.x264.YIFY.mp4")
    providers.tmdb_search = {
        "X-Men 2": [
            _hit(1320721, "The Second Uncanny Issue of X-Men! Making X2", "2003-11-25"),
            _hit(36658, "X2", "2003-04-27"),
        ]
    }
    providers.tmdb_movies = {
        1320721: _record(1320721, "The Second Uncanny Issue of X-Men! Making X2", "2003-11-25"),
        36658: _record(36658, "X2", "2003-04-27", "X2: X-Men United", "X-Men 2"),
    }

    enrich_pending(db, settings)

    assert (_get(db, item.id).tmdb_id, _get(db, item.id).title) == (36658, "X2")


def test_search_checks_only_the_first_candidates_whose_year_agrees(
    db: LibraryDB, movies: LibraryFolder, settings: LibrarySettings, providers: FakeProviders
) -> None:
    item = _add_movie(db, movies, "S/Shelter 2026 1080p WEB-DL HEVC x265 5.1 BONE.mkv")
    others = [_hit(100 + i, f"Shelter Island {i}", "2026-01-01") for i in range(metadata.MOVIE_CANDIDATES)]
    providers.tmdb_search = {"Shelter": [*others, _hit(200, "Shelter", "2026-01-30")]}
    providers.tmdb_movies = {c["id"]: _record(c["id"], c["title"], "2026-01-01") for c in others}
    providers.tmdb_movies[200] = _record(200, "Shelter", "2026-01-30")

    assert enrich_pending(db, settings).unmatched == 1
    assert _get(db, item.id).tmdb_id is None
    assert "api.themoviedb.org/3/movie/200" not in providers.requests


def test_unmatched_movie_is_searched_again_with_what_its_file_parses_to_now(
    db: LibraryDB, movies: LibraryFolder, settings: LibrarySettings, providers: FakeProviders
) -> None:
    # Scanned before box set folders named their movies: the item kept the scene file's title.
    rel = (
        "0-9/007.James.Bond.Complete.Set.1962-2015.1080p.BluRay.x264-ETRG/3.Goldfinger.1964/"
        "007.James.Bond.Goldfinger.1964.1080p.BluRay.x264.AC3-Ozlem.mp4"
    )
    item = _add_movie(db, movies, rel, title="007 James Bond Goldfinger")
    goldfinger = [_hit(658, "Goldfinger", "1964-09-20")]
    providers.tmdb_search = {"007 James Bond Goldfinger": goldfinger, "Goldfinger": goldfinger}
    providers.tmdb_movies = {658: _record(658, "Goldfinger", "1964-09-20")}

    report = enrich_pending(db, settings)

    movie = _get(db, item.id)
    assert (movie.tmdb_id, movie.title, movie.match_state) == (658, "Goldfinger", MatchState.MATCHED)
    assert providers.search_queries == ["007 James Bond Goldfinger", "Goldfinger"]
    assert report.matched == 1


def test_local_art_wins_over_provider_art(
    db: LibraryDB, movies: LibraryFolder, settings: LibrarySettings, providers: FakeProviders
) -> None:
    item = _add_movie(db, movies, "The Matrix (1999)/The.Matrix.1999.mkv")
    local_poster = Path(movies.path) / "The Matrix (1999)" / "poster.jpg"
    local_poster.write_bytes(_png("blue"))

    enrich_pending(db, settings)

    movie = _get(db, item.id)
    assert movie.poster == artwork_key(local_poster)
    assert movie.backdrop == artwork_key(MATRIX_BACKDROP)
    assert not any(r.endswith("f89U3ADr1oiB1s9GkdPOEpXUk5H.jpg") for r in providers.requests)


def test_artwork_failure_is_counted_and_never_fatal(
    db: LibraryDB, movies: LibraryFolder, settings: LibrarySettings, providers: FakeProviders
) -> None:
    providers.broken_images.add(MATRIX_BACKDROP)
    item = _add_movie(db, movies, "The Matrix (1999)/The.Matrix.1999.mkv")

    report = enrich_pending(db, settings)

    movie = _get(db, item.id)
    assert movie.tmdb_id == 603 and movie.poster is not None and movie.backdrop is None
    assert (report.matched, report.artwork, report.artwork_failed) == (1, 1, 1)


def test_without_keys_items_keep_parsed_titles_and_get_local_art_once(
    db: LibraryDB, movies: LibraryFolder, tv: LibraryFolder, tmp_path: Path, providers: FakeProviders
) -> None:
    keyless = LibrarySettings(data_dir=tmp_path / "data")
    item = _add_movie(db, movies, "The Matrix (1999)/The.Matrix.1999.mkv")
    (Path(movies.path) / "The Matrix (1999)" / "poster.jpg").write_bytes(_png())
    episode = _add_episode(db, tv, "Breaking Bad (2008)/Season 01/Breaking.Bad.S01E01.Pilot.mkv")
    (Path(tv.path) / "Breaking Bad (2008)" / "poster.jpg").write_bytes(_png())
    (Path(tv.path) / "Breaking Bad (2008)" / "season01-poster.jpg").write_bytes(_png())

    report = enrich_pending(db, keyless)

    assert providers.requests == []
    assert sorted(report.providers_disabled) == ["tmdb", "tvdb"]
    assert all("no API key" in m for m in report.messages)
    movie = _get(db, item.id)
    assert (movie.title, movie.match_state, movie.tmdb_id) == ("The Matrix", MatchState.UNMATCHED, None)
    assert _art_exists(keyless, movie.poster) and movie.backdrop is None
    season = _get(db, episode.parent_id or 0)
    series = _get(db, season.parent_id or 0)
    assert series.title == "Breaking Bad" and _art_exists(keyless, series.poster)
    assert _art_exists(keyless, season.poster)
    assert _get(db, episode.id).title == "Pilot"
    assert (report.matched, report.unmatched, report.failed, report.artwork) == (0, 0, 0, 3)

    assert enrich_pending(db, keyless).artwork == 0  # local art is looked for once


def test_local_art_in_a_bucketed_library(
    db: LibraryDB, movies: LibraryFolder, tv: LibraryFolder, tmp_path: Path, providers: FakeProviders
) -> None:
    keyless = LibrarySettings(data_dir=tmp_path / "data")
    shows = Path(tv.path)
    episode = _add_episode(db, tv, "B/Breaking Bad (2008)/Season 01/Breaking.Bad.S01E01.Pilot.mkv")
    (shows / "B" / "Breaking Bad (2008)" / "poster.jpg").write_bytes(_png("blue"))
    loose = _add_episode(db, tv, "B/Bluey.S01E01.mkv")
    (shows / "B" / "poster.jpg").write_bytes(_png())  # the bucket's, never a show's
    release = "B/Ballerina 2025 1080p AMZN WEB-DL-BYNDR"
    item = _add_movie(db, movies, f"{release}/Ballerina 2025 1080p AMZN WEB-DL-BYNDR.mkv")
    (Path(movies.path) / release / "Ballerina 2025 1080p AMZN WEB-DL-BYNDR.jpg").write_bytes(_png())

    enrich_pending(db, keyless)

    def series_of(episode_item: Item) -> Item:
        season = _get(db, episode_item.parent_id or 0)
        return _get(db, season.parent_id or 0)

    assert _art_exists(keyless, series_of(episode).poster)
    assert series_of(loose).poster is None
    assert _art_exists(keyless, _get(db, item.id).poster)


# -- provider trouble -----------------------------------------------------------


def test_offline_provider_is_skipped_and_the_next_run_retries(
    db: LibraryDB, movies: LibraryFolder, settings: LibrarySettings, providers: FakeProviders
) -> None:
    item = _add_movie(db, movies, "The Matrix (1999)/The.Matrix.1999.mkv")
    providers.online["tmdb"] = False

    report = enrich_pending(db, settings)

    assert "tmdb" in report.providers_disabled and any("offline" in m for m in report.messages)
    assert providers.api_calls("api.themoviedb.org") == []
    assert _get(db, item.id).match_state is MatchState.UNMATCHED

    providers.online["tmdb"] = True
    assert enrich_pending(db, settings).matched == 1
    assert _get(db, item.id).tmdb_id == 603


def test_provider_error_leaves_the_item_for_the_next_run(
    db: LibraryDB, movies: LibraryFolder, settings: LibrarySettings, providers: FakeProviders
) -> None:
    item = _add_movie(db, movies, "The Matrix (1999)/The.Matrix.1999.mkv")
    providers.tmdb_status = 500

    report = enrich_pending(db, settings)

    assert (report.matched, report.unmatched, report.failed) == (0, 0, 1)
    assert db.enrich_marks(item.id)[0] is None

    providers.tmdb_status = None
    assert enrich_pending(db, settings).matched == 1


def test_rejected_key_disables_the_provider_for_the_rest_of_the_run(
    db: LibraryDB, movies: LibraryFolder, settings: LibrarySettings, providers: FakeProviders
) -> None:
    _add_movie(db, movies, "The Matrix (1999)/The.Matrix.1999.mkv")
    _add_movie(db, movies, "Heat (1995)/Heat.1995.mkv")
    providers.tmdb_status = 401

    report = enrich_pending(db, settings)

    assert report.providers_disabled == ["tmdb"] and report.failed == 1
    assert any("key rejected" in m for m in report.messages)
    tmdb_calls = [r for r in providers.requests if r.startswith("api.themoviedb.org")]
    assert len(tmdb_calls) == 1  # the second movie was never sent


# -- pinned and manual matches --------------------------------------------------


def test_nfo_id_overrides_search_and_nfo_text_wins(
    db: LibraryDB, movies: LibraryFolder, settings: LibrarySettings, providers: FakeProviders
) -> None:
    item = _add_movie(db, movies, "Wrong Name (2010)/Wrong.Name.2010.mkv", tmdb_id=603, match_state=MatchState.NFO)
    (Path(movies.path) / "Wrong Name (2010)" / "movie.nfo").write_text(
        '<movie><title>Matrix (Director Cut)</title><uniqueid type="tmdb">603</uniqueid></movie>'
    )

    report = enrich_pending(db, settings)

    movie = _get(db, item.id)
    assert report.matched == 1
    assert providers.api_calls("api.themoviedb.org/3/search") == []
    assert (movie.tmdb_id, movie.match_state, movie.title, movie.year) == (
        603,
        MatchState.NFO,
        "Matrix (Director Cut)",
        1999,
    )
    assert movie.overview and movie.poster is not None


def test_imdb_only_movie_is_found_through_tmdb_find(
    db: LibraryDB, movies: LibraryFolder, settings: LibrarySettings, providers: FakeProviders
) -> None:
    item = _add_movie(db, movies, "Some Rip/rip.mkv", imdb_id="tt0133093", match_state=MatchState.NFO)

    enrich_pending(db, settings)

    assert _get(db, item.id).tmdb_id == 603
    assert "api.themoviedb.org/3/find/tt0133093" in providers.requests
    assert providers.api_calls("api.themoviedb.org/3/search") == []


def test_manual_match_is_never_replaced_by_enrich_pending(
    db: LibraryDB, movies: LibraryFolder, settings: LibrarySettings, providers: FakeProviders
) -> None:
    item = _add_movie(db, movies, "The Matrix (1999)/The.Matrix.1999.mkv")
    apply_match(db, settings, item.id, "tmdb", 603)
    pinned = _get(db, item.id)
    assert pinned.match_state is MatchState.MANUAL and pinned.title == "The Matrix"
    before = len(providers.requests)

    report = enrich_pending(db, settings)

    assert providers.requests[before:] == []
    assert report.matched == 0
    assert _get(db, item.id) == pinned


def test_match_onto_an_existing_provider_id_merges_and_keeps_progress(
    db: LibraryDB, movies: LibraryFolder, settings: LibrarySettings, providers: FakeProviders
) -> None:
    pinned = _add_movie(
        db, movies, "Matrix [nfo]/movie.mkv", title="The Matrix", tmdb_id=603, match_state=MatchState.NFO
    )
    copy = _add_movie(db, movies, "The Matrix (1999)/The.Matrix.1999.mkv")
    db.put_progress("alice", copy.id, 1200.0, duration_s=8160.0)
    assert copy.id != pinned.id

    enrich_pending(db, settings)

    assert db.get_item(copy.id) is None
    survivor = _get(db, pinned.id)
    assert survivor.tmdb_id == 603 and survivor.match_state is MatchState.NFO
    assert sorted(s.rel_path for s in db.item_sources(survivor.id)) == [
        "Matrix [nfo]/movie.mkv",
        "The Matrix (1999)/The.Matrix.1999.mkv",
    ]
    progress = db.get_progress("alice", survivor.id)
    assert progress is not None and progress.position_s == 1200.0


def test_apply_match_merges_into_the_item_with_that_id(
    db: LibraryDB, movies: LibraryFolder, settings: LibrarySettings, providers: FakeProviders
) -> None:
    matched = _add_movie(db, movies, "The Matrix (1999)/The.Matrix.1999.mkv")
    enrich_pending(db, settings)
    stray = _add_movie(db, movies, "Home Video (2003)/home.video.2003.mkv")
    db.put_progress("alice", stray.id, 60.0)

    survivor = apply_match(db, settings, stray.id, "tmdb", 603)

    assert survivor.id == matched.id and survivor.match_state is MatchState.MANUAL
    assert db.get_item(stray.id) is None
    assert len(db.item_sources(survivor.id)) == 2
    assert db.get_progress("alice", survivor.id) is not None


def test_apply_match_rejects_bad_requests_and_leaves_the_item_alone(
    db: LibraryDB, movies: LibraryFolder, tv: LibraryFolder, settings: LibrarySettings, providers: FakeProviders
) -> None:
    item = _add_movie(db, movies, "Home Video (2003)/home.video.2003.mkv")
    episode = _add_episode(db, tv, "Breaking Bad (2008)/Season 01/Breaking.Bad.S01E01.Pilot.mkv")

    with pytest.raises(MatchError, match="tvdb"):
        apply_match(db, settings, item.id, "tvdb", 81189)
    with pytest.raises(MatchError, match="no movie 42"):
        apply_match(db, settings, item.id, "tmdb", 42)
    with pytest.raises(MatchError):
        apply_match(db, settings, episode.id, "tvdb", 81189)
    with pytest.raises(MatchError):
        apply_match(db, settings, 9999, "tmdb", 603)
    assert _get(db, item.id) == item


def test_apply_match_without_reachable_provider_pins_and_enrich_fills_later(
    db: LibraryDB, movies: LibraryFolder, settings: LibrarySettings, providers: FakeProviders
) -> None:
    item = _add_movie(db, movies, "Home Video (2003)/home.video.2003.mkv")
    providers.tmdb_status = 500

    pinned = apply_match(db, settings, item.id, "tmdb", 603)

    assert (pinned.tmdb_id, pinned.match_state, pinned.metadata_at) == (603, MatchState.MANUAL, None)
    providers.tmdb_status = None
    assert enrich_pending(db, settings).matched == 1
    filled = _get(db, item.id)
    assert (filled.title, filled.match_state) == ("The Matrix", MatchState.MANUAL)
    assert providers.api_calls("api.themoviedb.org/3/search") == []


def test_clear_match_restores_the_scanned_state(
    db: LibraryDB, movies: LibraryFolder, settings: LibrarySettings, providers: FakeProviders
) -> None:
    item = _add_movie(db, movies, "Matrix (2000)/Matrix.2000.mkv")
    enrich_pending(db, settings)
    assert _get(db, item.id).title == "The Matrix"

    stamp = time.time()
    cleared = clear_match(db, item.id, now=stamp)

    assert (cleared.title, cleared.year, cleared.fallback_key) == ("Matrix", 2000, "movie:matrix:2000")
    assert cleared.match_state is MatchState.UNMATCHED
    assert (cleared.tmdb_id, cleared.imdb_id, cleared.overview, cleared.poster, cleared.metadata_at) == (
        None,
        None,
        None,
        None,
        None,
    )
    assert db.item_credits(item.id) == [] and db.search("fishburne").movies == []
    # The unmatch sticks: stamped as a lookup that found nothing, so the next run does not
    # search it again and re-accept the same hit; only after the retry interval.
    assert db.enrich_marks(item.id) == (stamp, None)
    assert db.metadata_pending(ItemKind.MOVIE, retry_before=stamp) == []
    assert [i.id for i in db.metadata_pending(ItemKind.MOVIE, retry_before=stamp + 1)] == [item.id]
    searches = len(providers.api_calls("api.themoviedb.org/3/search"))
    enrich_pending(db, settings)
    assert _get(db, item.id).match_state is MatchState.UNMATCHED and _get(db, item.id).title == "Matrix"
    assert len(providers.api_calls("api.themoviedb.org/3/search")) == searches


# -- series ---------------------------------------------------------------------


def test_series_match_fills_seasons_and_existing_episodes_only(
    db: LibraryDB, tv: LibraryFolder, settings: LibrarySettings, providers: FakeProviders
) -> None:
    pilot = _add_episode(db, tv, "Breaking Bad (2008)/Season 01/Breaking.Bad.S01E01.mkv")
    second = _add_episode(db, tv, "Breaking Bad (2008)/Season 01/Breaking.Bad.S01E02.mkv")
    unknown = _add_episode(db, tv, "Breaking Bad (2008)/Season 01/Breaking.Bad.S01E09.mkv")
    season_id = pilot.parent_id or 0
    series_id = _get(db, season_id).parent_id or 0

    report = enrich_pending(db, settings)

    series = _get(db, series_id)
    assert (series.title, series.tvdb_id, series.match_state, series.year) == (
        "Breaking Bad",
        81189,
        MatchState.MATCHED,
        2008,
    )
    assert series.genres == ["Drama", "Crime"] and _art_exists(settings, series.poster)
    assert [c.person for c in db.item_credits(series_id) if c.role is CreditRole.CAST]
    assert [s.season_no for s in db.children(series_id)] == [1]  # seasons 0 and 2 have no files: not created
    assert [e.episode_no for e in db.children(season_id)] == [1, 2, 9]
    first, cat = _get(db, pilot.id), _get(db, second.id)
    assert (first.title, cat.title) == ("Pilot", "Cat's in the Bag...")
    assert first.air_date and first.runtime_s and first.metadata_at is not None
    assert _art_exists(settings, first.still)
    assert _get(db, unknown.id).title == "Episode 9" and _get(db, unknown.id).metadata_at is None
    assert [e.item.title for e in db.episodes(season_id)] == ["Pilot", "Cat's in the Bag...", "Episode 9"]
    assert report.matched == 1

    calls = len(providers.requests)
    assert enrich_pending(db, settings).matched == 0  # the unknown episode waits for the retry interval
    assert len(providers.requests) == calls


def test_series_folder_with_a_bare_year_matches_on_the_retry_without_it(
    db: LibraryDB, tv: LibraryFolder, settings: LibrarySettings, providers: FakeProviders
) -> None:
    pilot = _add_episode(db, tv, "Breaking Bad 2008/Breaking.Bad.S01E01.mkv")
    series_id = _get(db, pilot.parent_id or 0).parent_id or 0
    assert (_get(db, series_id).title, _get(db, series_id).year) == ("Breaking Bad 2008", None)

    report = enrich_pending(db, settings)

    series = _get(db, series_id)
    assert (series.title, series.tvdb_id, series.year) == ("Breaking Bad", 81189, 2008)
    assert report.matched == 1
    assert len(providers.api_calls("api4.thetvdb.com/v4/search")) == 2  # full name first, then without the year


def test_new_episode_under_a_matched_series_is_filled_on_the_next_run(
    db: LibraryDB, tv: LibraryFolder, settings: LibrarySettings, providers: FakeProviders
) -> None:
    _add_episode(db, tv, "Breaking Bad (2008)/Season 01/Breaking.Bad.S01E01.mkv")
    enrich_pending(db, settings)
    searches = len(providers.api_calls("api4.thetvdb.com/v4/search"))

    late = _add_episode(db, tv, "Breaking Bad (2008)/Season 02/Breaking.Bad.S02E01.mkv")
    enrich_pending(db, settings)

    filled = _get(db, late.id)
    assert filled.title == "Seven Thirty-Seven" and filled.metadata_at is not None
    assert len(providers.api_calls("api4.thetvdb.com/v4/search")) == searches  # by id, no new search


def test_clear_match_on_a_series_resets_seasons_and_episodes(
    db: LibraryDB, tv: LibraryFolder, settings: LibrarySettings, providers: FakeProviders
) -> None:
    pilot = _add_episode(db, tv, "Breaking Bad (2008)/Season 01/Breaking.Bad.S01E01.Pilot.mkv")
    second = _add_episode(db, tv, "Breaking Bad (2008)/Season 01/Breaking.Bad.S01E02.mkv")
    season_id = pilot.parent_id or 0
    series_id = _get(db, season_id).parent_id or 0
    enrich_pending(db, settings)
    assert _get(db, second.id).title == "Cat's in the Bag..."

    cleared = clear_match(db, series_id)

    assert (cleared.title, cleared.tvdb_id, cleared.fallback_key) == ("Breaking Bad", None, "series:breaking bad 2008")
    assert (_get(db, pilot.id).title, _get(db, second.id).title) == ("Pilot", "Episode 2")
    assert _get(db, second.id).still is None and _get(db, season_id).title == "Season 1"


def test_search_candidates_per_kind_and_without_keys(
    tmp_path: Path, settings: LibrarySettings, providers: FakeProviders
) -> None:
    movies = search_candidates(settings, "movie", "the matrix", 1999)
    shows = search_candidates(settings, "series", "breaking bad")

    assert [(c.provider, c.provider_id) for c in movies[:1]] == [("tmdb", 603)]
    assert [(c.provider, c.provider_id) for c in shows[:1]] == [("tvdb", 81189)]
    assert search_candidates(LibrarySettings(data_dir=tmp_path), "movie", "the matrix") == []
    assert search_candidates(settings, "series", "   ") == []


# -- schema ---------------------------------------------------------------------


def test_v1_library_db_gains_the_bookkeeping_columns_and_keeps_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "library.db"
    with monkeypatch.context() as v1:
        v1.setattr(db_mod, "SCHEMA_VERSION", 1)
        with LibraryDB(path) as old:
            movie, _ = old.get_or_create_movie(title="Heat", year=1995, fallback_key="movie:heat:1995")
        with sqlite3.connect(path) as conn:
            columns = {r[1] for r in conn.execute("PRAGMA table_info(item)")}
        assert "metadata_attempted_at" not in columns

    with LibraryDB(path) as lib:
        assert lib.schema_version == 2
        assert lib.get_item(movie.id) == movie
        lib.set_metadata_attempted([movie.id], 5.0)
        assert lib.enrich_marks(movie.id) == (5.0, None)
        assert lib.metadata_pending(ItemKind.MOVIE, retry_before=1.0) == []
        assert [i.id for i in lib.metadata_pending(ItemKind.MOVIE, retry_before=10.0)] == [movie.id]
