"""`/video/api/library/*`: HTTP shapes, admin rule, progress, playback checks, speed on a big library."""

from __future__ import annotations

import shutil
import time
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from maneki.audio.serve.config import ServeConfig
from maneki.audio.serve.users import ResolvedUser, UserRegistry
from maneki.serve_app import accepts_media_token, create_combined_app
from maneki.settings import Settings, reset_settings_cache
from maneki.video.library.artwork import artwork_path
from maneki.video.library.config import FolderConfig, LibrarySettings, artwork_dir
from maneki.video.library.db import LibraryDB
from maneki.video.library.job import LibraryJob
from maneki.video.library.models import (
    Credit,
    CreditRole,
    FolderType,
    Item,
    ItemUpdate,
    LibraryFolder,
    Source,
    SourceProbe,
    SourceState,
)
from maneki.video.serve import create_app
from tests.conftest import require_ffmpeg

ITEM_CARD_KEYS = {"id", "kind", "title", "year", "poster_url", "connected", "added_at", "progress"}
SERIES_CARD_KEYS = ITEM_CARD_KEYS | {"episode_count", "unwatched_count"}
EPISODE_CARD_KEYS = {
    "id",
    "series_id",
    "series_title",
    "season_id",
    "season_no",
    "episode_no",
    "title",
    "still_url",
    "air_date",
    "runtime_s",
    "connected",
    "progress",
}
SEASON_CARD_KEYS = {
    "id",
    "series_id",
    "season_no",
    "title",
    "poster_url",
    "episode_count",
    "connected_count",
    "watched_count",
}
SOURCE_VIEW_KEYS = {
    "id",
    "state",
    "is_default",
    "folder_name",
    "file_name",
    "width",
    "height",
    "video_codec",
    "audio_codecs",
    "bitrate",
    "size",
    "duration_s",
}
ITEM_DETAIL_KEYS = {
    "id",
    "kind",
    "title",
    "original_title",
    "year",
    "overview",
    "genres",
    "rating",
    "runtime_s",
    "poster_url",
    "backdrop_url",
    "still_url",
    "tmdb_id",
    "tvdb_id",
    "imdb_id",
    "match_state",
    "connected",
    "added_at",
    "progress",
    "credits",
    "sources",
    "default_source_id",
    "series",
    "season",
    "season_no",
    "episode_no",
    "air_date",
    "next_episode",
}
PROGRESS_KEYS = {"position_s", "duration_s", "finished", "updated_at"}
SCAN_STATUS_KEYS = {"running", "phase", "done", "total", "started_at", "finished_at"}

POSTER_KEY = "ab12cd34"


class Library:
    """The fixture library: what was seeded, for the tests to look up."""

    def __init__(self, root: Path, db: LibraryDB, settings: LibrarySettings) -> None:
        self.root = root
        self.db = db
        self.settings = settings
        self.movies: LibraryFolder
        self.movies_copy: LibraryFolder
        self.tv: LibraryFolder
        self.heat: Item
        self.heat_1080: Source
        self.heat_720: Source
        self.alien: Item
        self.dark: Item
        self.dark_s1: Item
        self.dark_e1: Item
        self.dark_e2: Item
        self.dark_e1_source: Source


def _folder(db: LibraryDB, path: Path, type: FolderType) -> LibraryFolder:
    path.mkdir(parents=True, exist_ok=True)
    folder = db.upsert_folder(path, type)
    db.set_folder_online(folder.id, True)
    found = db.get_folder(folder.id)
    assert found is not None
    return found


def _source(db: LibraryDB, folder: LibraryFolder, rel_path: str, **probe: object) -> Source:
    file = Path(folder.path) / rel_path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(b"\x1a\x45\xdf\xa3" + b"x" * 1020)
    return db.insert_source(
        folder.id,
        rel_path,
        size=1024,
        mtime=1.0,
        fingerprint=f"1024:{rel_path}",
        probe=SourceProbe.model_validate({"duration_s": 120.0, **probe}),
    )


def _seed(lib: Library) -> None:
    db = lib.db
    media = lib.root / "media"
    lib.movies = _folder(db, media / "Movies", FolderType.MOVIES)
    lib.movies_copy = _folder(db, media / "Backup Movies", FolderType.MOVIES)
    lib.tv = _folder(db, media / "TV", FolderType.SERIES)

    heat, _ = db.get_or_create_movie(title="Heat", year=1995, fallback_key="movie:heat 1995")
    db.update_item(
        heat.id,
        ItemUpdate(genres=["Crime", "Drama"], overview="A heist crew.", poster=POSTER_KEY, rating=8.3, tmdb_id=949),
    )
    db.replace_credits(
        heat.id,
        [
            Credit(person="Al Pacino", role=CreditRole.CAST, character="Vincent Hanna", ord=0),
            Credit(person="Michael Mann", role=CreditRole.DIRECTOR, ord=1),
        ],
    )
    lib.heat_720 = _source(db, lib.movies_copy, "Heat.1995.720p.mkv", width=1280, height=720, video_codec="h264")
    lib.heat_1080 = _source(
        db, lib.movies, "Heat (1995)/Heat.1995.1080p.mkv", width=1920, height=1080, video_codec="h264"
    )
    db.link_source(heat.id, lib.heat_720.id)
    db.link_source(heat.id, lib.heat_1080.id)

    alien, _ = db.get_or_create_movie(title="Alien", year=1979, fallback_key="movie:alien 1979")
    db.update_item(alien.id, ItemUpdate(genres=["Horror"]))
    alien_source = _source(db, lib.movies, "Alien (1979)/Alien.mkv")
    db.link_source(alien.id, alien_source.id)
    db.mark_unseen_missing(lib.movies.id, seen_since=alien_source.last_seen_at + 1)
    db.mark_sources_seen([lib.heat_1080.id])

    dark, _ = db.get_or_create_series(title="Dark", year=2017, fallback_key="series:dark 2017")
    db.update_item(dark.id, ItemUpdate(genres=["Drama"]))
    s1, _ = db.get_or_create_season(dark.id, 1)
    e1, _ = db.get_or_create_episode(s1.id, 1, title="Secrets")
    e2, _ = db.get_or_create_episode(s1.id, 2, title="Lies")
    lib.dark_e1_source = _source(db, lib.tv, "Dark/Season 01/Dark.S01E01.mkv")
    db.link_source(e1.id, lib.dark_e1_source.id)
    db.link_source(e2.id, _source(db, lib.tv, "Dark/Season 01/Dark.S01E02.mkv").id)

    def _get(item_id: int) -> Item:
        item = db.get_item(item_id)
        assert item is not None
        return item

    lib.heat, lib.alien, lib.dark = _get(heat.id), _get(alien.id), _get(dark.id)
    lib.dark_s1, lib.dark_e1, lib.dark_e2 = _get(s1.id), _get(e1.id), _get(e2.id)


class _SignedIn(BaseHTTPMiddleware):
    """Stand-in for the bearer middleware: `X-User` is who signed in."""

    async def dispatch(self, request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        request.state.auth_on = True
        if user := request.headers.get("x-user"):
            request.state.username = user
        return await call_next(request)


ADA = {"X-User": "ada"}  # admin
BO = {"X-User": "bo"}


@pytest.fixture
def lib(tmp_path: Path) -> Iterator[Library]:
    settings = LibrarySettings(
        data_dir=tmp_path / "data",
        folders=[
            FolderConfig(path=tmp_path / "media" / "Movies", type=FolderType.MOVIES),
            FolderConfig(path=tmp_path / "media" / "Backup Movies", type=FolderType.MOVIES),
            FolderConfig(path=tmp_path / "media" / "TV", type=FolderType.SERIES),
        ],
    )
    db = LibraryDB(tmp_path / "data" / "library.db")
    library = Library(tmp_path, db, settings)
    _seed(library)
    yield library
    db.close()


def _noop(*_args: object, **_kwargs: object) -> None:
    return None


def _client(lib: Library) -> TestClient:
    root = lib.root / "served"
    root.mkdir(exist_ok=True)
    users = UserRegistry(
        root, [ResolvedUser(name="ada", password="pw", admin=True), ResolvedUser(name="bo", password="pw")]
    )
    job = LibraryJob(lib.db, lib.settings, scan=_noop, enrich=_noop, check_online=lambda _db: [], scan_folder=_noop)
    app = create_app(root, users=users, library_db=lib.db, library_job=job)
    app.add_middleware(_SignedIn)
    return TestClient(app)


@pytest.fixture
def client(lib: Library) -> TestClient:
    return _client(lib)


# -- browse shapes ----------------------------------------------------------------


def test_movies_page_shape_sort_and_connected_filter(lib: Library, client: TestClient) -> None:
    page = client.get("/api/library/movies", headers=ADA).json()
    assert set(page) == {"items", "total", "offset", "limit"}
    assert (page["total"], page["offset"], page["limit"]) == (2, 0, 60)
    assert [m["title"] for m in page["items"]] == ["Alien", "Heat"]
    heat = page["items"][1]
    # Movies carry no series counts: the client tells the two apart by those keys being absent.
    assert set(heat) == ITEM_CARD_KEYS
    assert heat["kind"] == "movie" and heat["year"] == 1995 and heat["connected"] is True
    assert heat["poster_url"] == f"/video/api/library/artwork/{POSTER_KEY}"
    assert page["items"][0]["connected"] is False

    connected = client.get("/api/library/movies?connected=true", headers=ADA).json()
    assert [m["title"] for m in connected["items"]] == ["Heat"] and connected["total"] == 1
    by_year = client.get("/api/library/movies?sort=year&order=desc", headers=ADA).json()
    assert [m["title"] for m in by_year["items"]] == ["Heat", "Alien"]
    crime = client.get("/api/library/movies?genre=Crime", headers=ADA).json()
    assert [m["title"] for m in crime["items"]] == ["Heat"]
    paged = client.get("/api/library/movies?offset=1&limit=1", headers=ADA).json()
    assert [m["title"] for m in paged["items"]] == ["Heat"] and paged["total"] == 2
    assert client.get("/api/library/movies?sort=rating", headers=ADA).status_code == 422
    assert client.get("/api/library/movies?limit=100000", headers=ADA).status_code == 422


def test_series_page_carries_episode_counts(client: TestClient) -> None:
    page = client.get("/api/library/series", headers=ADA).json()
    [dark] = page["items"]
    assert set(dark) == SERIES_CARD_KEYS
    assert (dark["kind"], dark["episode_count"], dark["unwatched_count"], dark["progress"]) == ("series", 2, 2, None)


def test_genres_per_kind(client: TestClient) -> None:
    assert client.get("/api/library/genres?kind=movie", headers=ADA).json() == ["Crime", "Drama", "Horror"]
    assert client.get("/api/library/genres?kind=series", headers=ADA).json() == ["Drama"]
    assert client.get("/api/library/genres?kind=episode", headers=ADA).status_code == 422


def test_movie_detail_shows_sources_by_display_name_only(lib: Library, client: TestClient) -> None:
    response = client.get(f"/api/library/items/{lib.heat.id}", headers=BO)
    detail = response.json()
    assert set(detail) == ITEM_DETAIL_KEYS
    assert (detail["kind"], detail["title"], detail["tmdb_id"], detail["match_state"]) == (
        "movie",
        "Heat",
        949,
        "unmatched",
    )
    assert detail["genres"] == ["Crime", "Drama"] and detail["connected"] is True
    assert detail["credits"] == [
        {"person": "Al Pacino", "role": "cast", "character": "Vincent Hanna", "profile_url": None},
        {"person": "Michael Mann", "role": "director", "character": None, "profile_url": None},
    ]
    # Best source first and marked default: the 1080p copy beats the 720p one.
    first, second = detail["sources"]
    assert set(first) == SOURCE_VIEW_KEYS
    assert detail["default_source_id"] == lib.heat_1080.id == first["id"]
    assert (first["is_default"], second["is_default"]) == (True, False)
    assert (first["folder_name"], first["file_name"]) == ("Movies", "Heat.1995.1080p.mkv")
    assert (second["folder_name"], second["file_name"]) == ("Backup Movies", "Heat.1995.720p.mkv")
    assert (first["state"], first["height"], first["duration_s"]) == ("connected", 1080, 120.0)
    assert (detail["series"], detail["season"], detail["next_episode"], detail["episode_no"]) == (None,) * 4
    # No absolute path of the disk ever reaches a client.
    assert str(lib.root) not in response.text


def test_episode_detail_links_season_series_and_next_episode(lib: Library, client: TestClient) -> None:
    detail = client.get(f"/api/library/items/{lib.dark_e1.id}", headers=ADA).json()
    assert detail["kind"] == "episode"
    assert detail["series"] == {"id": lib.dark.id, "title": "Dark"}
    assert detail["season"] == {"id": lib.dark_s1.id, "season_no": 1}
    assert (detail["season_no"], detail["episode_no"]) == (1, 1)
    assert set(detail["next_episode"]) == EPISODE_CARD_KEYS
    assert detail["next_episode"]["id"] == lib.dark_e2.id
    assert [s["file_name"] for s in detail["sources"]] == ["Dark.S01E01.mkv"]

    series = client.get(f"/api/library/items/{lib.dark.id}", headers=ADA).json()
    assert (series["kind"], series["sources"], series["default_source_id"]) == ("series", [], None)
    assert client.get("/api/library/items/99999", headers=ADA).status_code == 404


def test_seasons_and_episodes(lib: Library, client: TestClient) -> None:
    [season] = client.get(f"/api/library/series/{lib.dark.id}/seasons", headers=ADA).json()
    assert set(season) == SEASON_CARD_KEYS
    assert (season["id"], season["series_id"], season["season_no"], season["title"]) == (
        lib.dark_s1.id,
        lib.dark.id,
        1,
        "Season 1",
    )
    assert (season["episode_count"], season["connected_count"], season["watched_count"]) == (2, 2, 0)

    episodes = client.get(f"/api/library/seasons/{lib.dark_s1.id}/episodes", headers=ADA).json()
    assert [set(e) for e in episodes] == [EPISODE_CARD_KEYS] * 2
    assert [(e["episode_no"], e["title"], e["series_title"]) for e in episodes] == [
        (1, "Secrets", "Dark"),
        (2, "Lies", "Dark"),
    ]
    # A series id is not a season, and the other way round.
    assert client.get(f"/api/library/seasons/{lib.dark.id}/episodes", headers=ADA).status_code == 404
    assert client.get(f"/api/library/series/{lib.dark_s1.id}/seasons", headers=ADA).status_code == 404


def test_search_groups_by_kind(client: TestClient) -> None:
    hits = client.get("/api/library/search?q=hea", headers=ADA).json()
    assert set(hits) == {"movies", "series", "episodes"}
    assert [m["title"] for m in hits["movies"]] == ["Heat"]
    assert client.get("/api/library/search?q=pacino", headers=ADA).json()["movies"][0]["title"] == "Heat"
    episodes = client.get("/api/library/search?q=secrets", headers=ADA).json()["episodes"]
    assert [set(e) for e in episodes] == [EPISODE_CARD_KEYS]
    assert client.get("/api/library/search?q=", headers=ADA).json() == {"movies": [], "series": [], "episodes": []}


def test_home_rows_and_continue_watching_per_user(lib: Library, client: TestClient) -> None:
    # Saved through the repository with explicit times, so "newest first" is deterministic.
    lib.db.put_progress("ada", lib.heat.id, 600.0, duration_s=6000.0, now=1000.0)
    lib.db.put_progress("ada", lib.dark_e2.id, 60.0, duration_s=3000.0, now=2000.0)
    home = client.get("/api/library/home", headers=ADA).json()
    assert set(home) == {"continue_watching", "recent_movies", "recent_episodes"}
    episode, movie = home["continue_watching"]
    # An episode is the entry carrying `episode_no`; a movie card has none.
    assert set(episode) == EPISODE_CARD_KEYS and episode["id"] == lib.dark_e2.id
    assert set(movie) == ITEM_CARD_KEYS and movie["id"] == lib.heat.id
    assert movie["progress"]["position_s"] == 600.0
    assert {m["title"] for m in home["recent_movies"]} == {"Heat", "Alien"}
    assert [set(e) for e in home["recent_episodes"]] == [EPISODE_CARD_KEYS] * 2
    # Another account has watched nothing.
    assert client.get("/api/library/home", headers=BO).json()["continue_watching"] == []


def test_status_shape(lib: Library, client: TestClient) -> None:
    status = client.get("/api/library/status", headers=BO).json()
    assert set(status) == {"scan", "keys", "folders"}
    assert set(status["scan"]) == SCAN_STATUS_KEYS
    assert (status["scan"]["running"], status["scan"]["phase"]) == (False, "idle")
    assert status["keys"] == {"tmdb": False, "tvdb": False}
    assert status["folders"] == {"online": 3, "offline": 0}


def test_artwork_is_served_with_long_cache_and_validated(lib: Library, client: TestClient) -> None:
    grid = artwork_path(artwork_dir(lib.settings), POSTER_KEY, "grid")
    grid.parent.mkdir(parents=True, exist_ok=True)
    grid.write_bytes(b"\xff\xd8\xff\xe0jpeg")
    response = client.get(f"/api/library/artwork/{POSTER_KEY}?size=grid", headers=BO)
    assert response.status_code == 200 and response.content == b"\xff\xd8\xff\xe0jpeg"
    assert response.headers["content-type"] == "image/jpeg"
    assert "max-age=31536000" in response.headers["cache-control"]
    # Default size is the grid rendition; the detail one was never fetched.
    assert client.get(f"/api/library/artwork/{POSTER_KEY}", headers=BO).status_code == 200
    assert client.get(f"/api/library/artwork/{POSTER_KEY}?size=detail", headers=BO).status_code == 404
    assert client.get(f"/api/library/artwork/{POSTER_KEY}?size=huge", headers=BO).status_code == 422
    assert client.get("/api/library/artwork/..%2Fdata?size=grid", headers=BO).status_code == 404
    assert client.get("/api/library/artwork/ABCD?size=grid", headers=BO).status_code == 404


def test_library_media_routes_take_the_url_token() -> None:
    assert accepts_media_token("GET", f"/video/api/library/artwork/{POSTER_KEY}")
    assert accepts_media_token("GET", "/video/api/library/sources/4/hls/index.m3u8")
    assert accepts_media_token("GET", "/video/api/library/sources/4/subtitles/en")
    assert not accepts_media_token("GET", "/video/api/library/movies")
    assert not accepts_media_token("POST", "/video/api/library/scan")


# -- progress ---------------------------------------------------------------------


def test_progress_round_trip_with_finished(lib: Library, client: TestClient) -> None:
    url = f"/api/library/items/{lib.heat.id}/progress"
    assert client.get(url, headers=ADA).json() == {
        "position_s": 0.0,
        "duration_s": None,
        "finished": False,
        "updated_at": 0.0,
    }
    saved = client.put(url, json={"position_s": 600, "duration_s": 6000, "source_id": lib.heat_720.id}, headers=ADA)
    assert saved.status_code == 200
    assert set(saved.json()) == PROGRESS_KEYS
    assert (saved.json()["position_s"], saved.json()["finished"]) == (600.0, False)
    # `finished: true` forces it, wherever the player is.
    forced = client.put(url, json={"position_s": 610, "duration_s": 6000, "finished": True}, headers=ADA).json()
    assert forced["finished"] is True
    # Otherwise the folder browser's tail rule decides: the credits count as watched...
    tail = client.put(url, json={"position_s": 5950, "duration_s": 6000, "finished": False}, headers=ADA).json()
    assert tail["finished"] is True
    # ...and the middle does not.
    middle = client.put(url, json={"position_s": 3000, "duration_s": 6000}, headers=ADA).json()
    assert middle["finished"] is False
    assert client.get(url, headers=ADA).json()["position_s"] == 3000.0
    # Each account has its own place.
    assert client.get(url, headers=BO).json()["position_s"] == 0.0

    assert client.delete(url, headers=ADA).status_code == 204
    assert client.get(url, headers=ADA).json()["position_s"] == 0.0


def test_progress_refuses_foreign_sources_and_non_playable_items(lib: Library, client: TestClient) -> None:
    url = f"/api/library/items/{lib.heat.id}/progress"
    foreign = client.put(url, json={"position_s": 1, "source_id": lib.dark_e1_source.id}, headers=ADA)
    assert foreign.status_code == 422
    assert client.put(url, json={"position_s": -1}, headers=ADA).status_code == 422
    assert client.get(f"/api/library/items/{lib.dark.id}/progress", headers=ADA).status_code == 404
    assert client.put("/api/library/items/99999/progress", json={"position_s": 1}, headers=ADA).status_code == 404


def test_signed_out_requests_are_refused(lib: Library, client: TestClient) -> None:
    assert client.get("/api/library/movies").status_code == 401
    assert client.post("/api/library/scan").status_code == 401


# -- admin ------------------------------------------------------------------------


def test_only_an_admin_starts_a_rescan(lib: Library) -> None:
    with _client(lib) as client:
        job = client.app.state.library_job  # type: ignore[attr-defined]
        client.portal.call(job.start)  # type: ignore[union-attr]
        refused = client.post("/api/library/scan", headers=BO)
        assert refused.status_code == 403
        deadline = time.monotonic() + 5
        while job.status().running and time.monotonic() < deadline:
            time.sleep(0.01)
        accepted = client.post("/api/library/scan", headers=ADA)
        assert accepted.status_code == 202 and accepted.json() == {"started": True}
        client.portal.call(job.stop)  # type: ignore[union-attr]


# -- playback ---------------------------------------------------------------------


def test_manifest_then_409_once_the_file_is_removed(lib: Library, client: TestClient) -> None:
    require_ffmpeg()
    sid = lib.heat_1080.id
    manifest = client.get(f"/api/library/sources/{sid}/hls/index.m3u8", headers=BO)
    assert manifest.status_code == 200
    assert manifest.headers["content-type"].startswith("application/vnd.apple.mpegurl")
    assert "#EXT-X-ENDLIST" in manifest.text

    (Path(lib.movies.path) / lib.heat_1080.rel_path).unlink()
    gone = client.get(f"/api/library/sources/{sid}/hls/index.m3u8", headers=BO)
    assert gone.status_code == 409 and gone.json() == {"detail": "This source is not connected."}
    source = lib.db.get_source(sid)
    assert source is not None and source.state == SourceState.MISSING and source.missing_since is not None
    # The other copy keeps the movie connected, and it is the default now.
    detail = client.get(f"/api/library/items/{lib.heat.id}", headers=BO).json()
    assert detail["connected"] is True and detail["default_source_id"] == lib.heat_720.id
    # Segments of the now missing source are refused too.
    assert client.get(f"/api/library/sources/{sid}/hls/seg-0000.ts", headers=BO).status_code == 409


def test_segment_request_stats_the_file_too(lib: Library, client: TestClient) -> None:
    require_ffmpeg()
    sid = lib.dark_e1_source.id
    assert client.get(f"/api/library/sources/{sid}/hls/index.m3u8", headers=BO).status_code == 200
    (Path(lib.tv.path) / lib.dark_e1_source.rel_path).unlink()
    assert client.get(f"/api/library/sources/{sid}/hls/seg-0000.ts", headers=BO).status_code == 409
    source = lib.db.get_source(sid)
    assert source is not None and source.state == SourceState.MISSING
    episode = lib.db.get_item(lib.dark_e1.id)
    assert episode is not None and episode.connected is False


def test_a_vanished_folder_answers_409_without_marking_missing(lib: Library, client: TestClient) -> None:
    shutil.rmtree(lib.movies_copy.path)
    sid = lib.heat_720.id
    assert client.get(f"/api/library/sources/{sid}/hls/index.m3u8", headers=BO).status_code == 409
    # The volume went, not the file: the mount poller flips it offline, never missing.
    source = lib.db.get_source(sid)
    assert source is not None and source.state == SourceState.CONNECTED


def test_a_source_not_connected_is_refused_before_any_stat(lib: Library, client: TestClient) -> None:
    [alien_source] = lib.db.item_sources(lib.alien.id)
    assert alien_source.state == SourceState.MISSING
    assert client.get(f"/api/library/sources/{alien_source.id}/hls/index.m3u8", headers=BO).status_code == 409
    lib.db.set_folder_sources_state(lib.tv.id, SourceState.OFFLINE)
    offline = client.get(f"/api/library/sources/{lib.dark_e1_source.id}/hls/index.m3u8", headers=BO)
    assert offline.status_code == 409
    assert client.get("/api/library/sources/99999/hls/index.m3u8", headers=BO).status_code == 404
    assert client.get(f"/api/library/sources/{lib.heat_720.id}/hls/.secret", headers=BO).status_code == 400


def test_session_cancel_is_idempotent(lib: Library, client: TestClient) -> None:
    response = client.delete(f"/api/library/sources/{lib.heat_720.id}/session", headers=BO)
    assert response.status_code == 200 and response.json() == {"cancelled": 0}


def test_a_file_replaced_in_place_gets_a_fresh_hls_session(lib: Library, client: TestClient) -> None:
    """Segments transcoded from the old file must never be served for the new one under the same id."""
    require_ffmpeg()
    sid = lib.heat_720.id
    hls = client.app.state.hls_manager  # type: ignore[attr-defined]
    assert client.get(f"/api/library/sources/{sid}/hls/index.m3u8", headers=BO).status_code == 200
    [before] = [key for key in hls.sessions if key.startswith(f"lib-{sid}-")]
    lib.db.update_source_probe(
        sid, size=2048, mtime=2.0, fingerprint="2048:new", probe=SourceProbe(duration_s=240.0, height=720)
    )
    assert client.get(f"/api/library/sources/{sid}/hls/index.m3u8", headers=BO).status_code == 200
    after = {key for key in hls.sessions if key.startswith(f"lib-{sid}-")} - {before}
    assert len(after) == 1
    assert hls.sessions[after.pop()].duration_s == 240.0


def test_subtitles_of_a_source(lib: Library, client: TestClient) -> None:
    video = Path(lib.movies.path) / lib.heat_1080.rel_path
    video.with_suffix(".en.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nHello\n")
    tracks = client.get(f"/api/library/sources/{lib.heat_1080.id}/subtitles", headers=BO).json()
    [english] = [t for t in tracks if t["kind"] == "sidecar"]
    assert english["url"] == f"/api/library/sources/{lib.heat_1080.id}/subtitles/en"
    assert english["default"] is True
    vtt = client.get(english["url"], headers=BO)
    assert vtt.status_code == 200 and vtt.text.startswith("WEBVTT") and "Hello" in vtt.text
    assert client.get(f"/api/library/sources/{lib.heat_1080.id}/subtitles/fr", headers=BO).status_code == 404
    video.unlink()
    assert client.get(f"/api/library/sources/{lib.heat_1080.id}/subtitles", headers=BO).status_code == 409


# -- capabilities -----------------------------------------------------------------


def _combined(tmp_path: Path, toml: str) -> TestClient:
    settings_file = tmp_path / "maneki.toml"
    settings_file.write_text(toml)
    Settings.model_config["toml_file"] = str(settings_file)
    reset_settings_cache()
    root = tmp_path / "root"
    root.mkdir()
    return TestClient(create_combined_app(root=root, audio_cfg=ServeConfig(username="a", password="a")))


def test_capabilities_report_the_library_when_folders_are_configured(tmp_path: Path) -> None:
    movies = tmp_path / "Movies"
    movies.mkdir()
    toml = f'[library]\ndata_dir = "{tmp_path / "data"}"\n\n[[library.folders]]\npath = "{movies}"\ntype = "movies"\n'
    # Entering the client runs the server lifespan: the library job starts and stops with it.
    with _combined(tmp_path, toml) as client:
        assert client.get("/capabilities").json()["library"] is True
        # The video app is mounted for it even though the root holds no video.
        assert client.get("/video/capabilities").json()["library"] is True
        assert client.get("/video/api/library/movies").json()["total"] == 0
        assert set(client.get("/video/api/library/status").json()["scan"]) == SCAN_STATUS_KEYS
    assert (tmp_path / "data" / "library.db").is_file()


def test_first_folder_added_without_a_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    movies = tmp_path / "Movies"
    (movies / "Heat (1995)").mkdir(parents=True)
    (movies / "Heat (1995)" / "Heat.1995.mkv").write_bytes(b"not really a movie" * 64)
    monkeypatch.setenv("MANEKI_CONFIG", str(tmp_path / "maneki.toml"))  # the file the admin API writes
    with _combined(tmp_path, f'[library]\ndata_dir = "{tmp_path / "data"}"\n') as client:
        # No folders yet: the library is off for clients, but its API is there for the admin.
        assert client.get("/capabilities").json()["library"] is False
        assert client.get("/video/capabilities").json()["library"] is False
        assert client.get("/video/api/library/folders").json() == []

        added = client.post("/video/api/library/folders", json={"path": str(movies), "type": "movies"})

        assert added.status_code == 200, added.text
        assert client.get("/capabilities").json()["library"] is True
        assert client.get("/video/capabilities").json()["library"] is True
        deadline = time.monotonic() + 10
        while client.get("/video/api/library/movies").json()["total"] == 0 and time.monotonic() < deadline:
            time.sleep(0.02)
        [heat] = client.get("/video/api/library/movies").json()["items"]
        assert (heat["title"], heat["year"]) == ("Heat", 1995)


# -- speed ------------------------------------------------------------------------


def test_movies_page_over_5k_items_answers_well_under_100ms(tmp_path: Path) -> None:
    db = LibraryDB(tmp_path / "big" / "library.db")
    folder = db.upsert_folder(tmp_path / "m", FolderType.MOVIES)
    with db.transaction():
        for n in range(5000):
            movie, _ = db.get_or_create_movie(title=f"Movie {n:05d}", year=1950 + n % 70, fallback_key=f"m{n}")
            source = db.insert_source(folder.id, f"m{n}.mkv", size=1, mtime=1.0, fingerprint=f"1:{n}")
            db.link_source(movie.id, source.id)
            db.update_item(movie.id, ItemUpdate(genres=["Drama"] if n % 3 else ["Comedy"], poster=f"{n:08x}"))
            db.put_progress("default", movie.id, 10.0)
    settings = LibrarySettings(data_dir=tmp_path / "big")
    job = LibraryJob(db, settings, scan=_noop, enrich=_noop, check_online=lambda _db: [], scan_folder=_noop)
    client = TestClient(create_app(tmp_path, library_db=db, library_job=job))
    queries = (
        "",
        "sort=year&order=desc",
        "sort=added&order=desc",
        "genre=Comedy&connected=true",
        "offset=4900",
    )
    client.get("/api/library/movies")  # warm-up: first request builds the route's models
    worst = 0.0
    for query in queries:
        started = time.perf_counter()
        page = client.get(f"/api/library/movies?{query}").json()
        worst = max(worst, time.perf_counter() - started)
        assert len(page["items"]) == 60 and page["items"][0]["progress"]["position_s"] == 10.0
    assert worst < 0.1, f"slowest movies page took {worst * 1000:.0f} ms"
    db.close()
