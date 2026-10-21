"""Library admin routes: fix match, folders (writing `maneki.toml`), remove missing, admin-only access.

The provider and filesystem side (`metadata.search_candidates` / `apply_match` /
`clear_match`, `scanner.sync_folders`) is replaced with recording stand-ins that
follow the contract; `metadata.MatchError` stays the real one.
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict

from maneki.settings import Settings, get_settings, reset_settings_cache
from maneki.video.library import metadata, scanner
from maneki.video.library.api_admin import build_library_admin_router
from maneki.video.library.config import LibrarySettings
from maneki.video.library.db import LibraryDB
from maneki.video.library.models import (
    FolderType,
    Item,
    ItemKind,
    ItemUpdate,
    LibraryFolder,
    MatchState,
    SourceState,
)
from maneki.video.library.providers.models import MatchCandidate, ProviderAuthError, ProviderError

BASE = "/video/api/library"
ADMIN = {"x-test-user": "admin"}
VIEWER = {"x-test-user": "viewer"}


class Calls(BaseModel):
    """What the injected callables and the fake stage modules were asked to do."""

    scans: list[bool] = []
    synced: list[list[str]] = []
    searches: list[tuple[str, str, int | None]] = []
    matches: list[tuple[int, str, int]] = []
    cleared: list[int] = []
    search_fails_with: str | None = None  # set to make search_candidates raise ProviderError


class Detail(BaseModel):
    """Stand-in for the stage 4 `ItemDetail`: enough to see which item and state came back."""

    id: int
    title: str
    match_state: MatchState
    tmdb_id: int | None
    tvdb_id: int | None


class Harness(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    client: TestClient
    db: LibraryDB
    config: Path
    calls: Calls
    media: Path


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A temp `maneki.toml` behind `MANEKI_CONFIG` and `get_settings()`."""
    cfg = tmp_path / "maneki.toml"
    for key in [k for k in os.environ if k.startswith("MANEKI_")]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MANEKI_CONFIG", str(cfg))
    Settings.model_config["toml_file"] = str(cfg)  # restored by the conftest isolation fixture
    cfg.write_text(
        '# my config\n[library]\ntmdb_api_key = "keep"\ntvdb_api_key = "keep"\n\n[server]\nusername = "admin"\n',
        encoding="utf-8",
    )
    reset_settings_cache()
    yield cfg
    reset_settings_cache()


@pytest.fixture
def h(tmp_path: Path, config: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Harness]:
    db = LibraryDB(tmp_path / "data" / "library.db")
    calls = Calls()

    def search_candidates(
        settings: LibrarySettings, kind: Literal["movie", "series"], query: str, year: int | None = None
    ) -> list[MatchCandidate]:
        if calls.search_fails_with:
            raise ProviderError(calls.search_fails_with)
        calls.searches.append((kind, query, year))
        provider: Literal["tmdb", "tvdb"] = "tmdb" if kind == "movie" else "tvdb"
        return [MatchCandidate(provider=provider, provider_id=603, title=query.title(), year=year)]

    def apply_match(
        db: LibraryDB, settings: LibrarySettings, item_id: int, provider: Literal["tmdb", "tvdb"], provider_id: int
    ) -> Item:
        # The contract: pin as `manual`, merging into an item that already has the provider id.
        calls.matches.append((item_id, provider, provider_id))
        item = db.get_item(item_id)
        assert item is not None
        other = db.find_item(item.kind, tmdb_id=provider_id if provider == "tmdb" else None)
        if other is not None and other.id != item_id:
            item = db.merge_items(item_id, other.id)
        ids = ItemUpdate(tmdb_id=provider_id) if provider == "tmdb" else ItemUpdate(tvdb_id=provider_id)
        db.update_item(item.id, ids)
        return db.set_match_state(item.id, MatchState.MANUAL)

    def clear_match(db: LibraryDB, item_id: int) -> Item:
        calls.cleared.append(item_id)
        db.update_item(item_id, ItemUpdate(tmdb_id=None, tvdb_id=None))
        return db.set_match_state(item_id, MatchState.UNMATCHED)

    def sync_folders(db: LibraryDB, settings: LibrarySettings) -> list[LibraryFolder]:
        calls.synced.append([str(f.path) for f in settings.folders])
        for folder in settings.folders:
            db.upsert_folder(folder.path, folder.type)
        return db.list_folders()

    for fn in (search_candidates, apply_match, clear_match):
        monkeypatch.setattr(metadata, fn.__name__, fn)
    monkeypatch.setattr(scanner, "sync_folders", sync_folders)

    def item_detail(item_id: int, request: Request) -> BaseModel:
        item = db.get_item(item_id)
        if item is None:
            raise HTTPException(status_code=404, detail="no item")
        return Detail(
            id=item.id, title=item.title, match_state=item.match_state, tmdb_id=item.tmdb_id, tvdb_id=item.tvdb_id
        )

    def request_scan(full: bool) -> bool:
        calls.scans.append(full)
        return True

    app = FastAPI()
    app.include_router(
        build_library_admin_router(
            db=db,
            settings_provider=lambda: get_settings().library,
            job_request_scan=request_scan,
            is_admin=lambda request: request.headers.get("x-test-user") == "admin",
            item_detail=item_detail,
        ),
        prefix=BASE,
    )
    media = tmp_path / "media"
    media.mkdir()
    with TestClient(app) as client:
        yield Harness(client=client, db=db, config=config, calls=calls, media=media)
    db.close()


def _dir(h: Harness, name: str) -> Path:
    path = h.media / name
    path.mkdir(exist_ok=True)
    return path


def _movie(h: Harness, folder: LibraryFolder, title: str, *files: str) -> Item:
    item, _ = h.db.get_or_create_movie(title=title, fallback_key=title.lower())
    for rel in files or (f"{title}.mkv",):
        source = h.db.get_source_by_path(folder.id, rel) or h.db.insert_source(
            folder.id, rel, size=1, mtime=1.0, fingerprint=f"1:{folder.id}:{rel}"
        )
        h.db.link_source(item.id, source.id)
    return item


def _config_folders(h: Harness) -> list[dict[str, Any]]:
    folders: list[dict[str, Any]] = (
        tomllib.loads(h.config.read_text(encoding="utf-8")).get("library", {}).get("folders", [])
    )
    return folders


# -- admin only -------------------------------------------------------------------

ROUTES: list[tuple[str, str, dict[str, Any]]] = [
    ("GET", "/match/search", {"params": {"kind": "movie", "q": "matrix"}}),
    ("POST", "/items/{item_id}/match", {"json": {"provider": "tmdb", "provider_id": 603}}),
    ("DELETE", "/items/{item_id}/match", {}),
    ("GET", "/folders", {}),
    ("POST", "/folders", {"json": {"path": "{dir}", "type": "movies"}}),
    ("PATCH", "/folders/{folder_id}", {"json": {"type": "series"}}),
    ("DELETE", "/folders/{folder_id}", {}),
    ("POST", "/cleanup/missing", {"params": {"dry_run": "false"}}),
]


def test_every_admin_route_is_listed(h: Harness) -> None:
    app = h.client.app
    assert isinstance(app, FastAPI)
    mounted = {
        (method.upper(), path.removeprefix(BASE)) for path, ops in app.openapi()["paths"].items() for method in ops
    }
    assert mounted == {(method, path) for method, path, _ in ROUTES}


@pytest.mark.parametrize(("method", "path", "kwargs"), ROUTES, ids=[f"{m} {p}" for m, p, _ in ROUTES])
def test_non_admin_gets_403_and_changes_nothing(h: Harness, method: str, path: str, kwargs: dict[str, Any]) -> None:
    folder = h.db.upsert_folder(_dir(h, "Movies"), FolderType.MOVIES)
    movie = _movie(h, folder, "Matrix")
    h.db.set_folder_sources_state(folder.id, SourceState.MISSING)
    before = h.config.read_text(encoding="utf-8")
    url = BASE + path.format(item_id=movie.id, folder_id=folder.id)
    if "json" in kwargs and "path" in kwargs["json"]:
        kwargs = {"json": {**kwargs["json"], "path": str(_dir(h, "New"))}}

    r = h.client.request(method, url, headers=VIEWER, **kwargs)

    assert r.status_code == 403
    assert h.config.read_text(encoding="utf-8") == before
    assert h.calls == Calls()
    assert [f.type for f in h.db.list_folders()] == [FolderType.MOVIES]
    assert len(h.db.item_sources(movie.id)) == 1


# -- fix match --------------------------------------------------------------------


def test_match_search_passes_kind_query_and_year(h: Harness) -> None:
    r = h.client.get(
        f"{BASE}/match/search", params={"kind": "series", "q": " doctor who ", "year": 2005}, headers=ADMIN
    )
    assert r.status_code == 200
    assert r.json() == [
        {
            "provider": "tvdb",
            "provider_id": 603,
            "title": "Doctor Who",
            "year": 2005,
            "overview": None,
            "poster_url": None,
        }
    ]
    assert h.calls.searches == [("series", "doctor who", 2005)]


@pytest.mark.parametrize("params", [{"kind": "episode", "q": "x"}, {"kind": "movie"}, {"kind": "movie", "q": ""}])
def test_match_search_rejects_bad_kind_or_missing_query(h: Harness, params: dict[str, str]) -> None:
    assert h.client.get(f"{BASE}/match/search", params=params, headers=ADMIN).status_code == 422
    assert h.calls.searches == []


def test_match_search_provider_failure_is_502(h: Harness) -> None:
    h.calls.search_fails_with = "tmdb answered 503"
    r = h.client.get(f"{BASE}/match/search", params={"kind": "movie", "q": "x"}, headers=ADMIN)
    assert r.status_code == 502
    assert "tmdb answered 503" in r.json()["detail"]


def test_match_search_without_the_provider_key_says_so(h: Harness) -> None:
    h.config.write_text('[library]\ntvdb_api_key = "set"\n', encoding="utf-8")
    reset_settings_cache()

    r = h.client.get(f"{BASE}/match/search", params={"kind": "movie", "q": "heat"}, headers=ADMIN)

    assert r.status_code == 409 and "No TMDB API key" in r.json()["detail"]
    assert h.client.get(f"{BASE}/match/search", params={"kind": "series", "q": "x"}, headers=ADMIN).status_code == 200
    h.config.write_text("[library]\n", encoding="utf-8")
    reset_settings_cache()
    r = h.client.get(f"{BASE}/match/search", params={"kind": "series", "q": "x"}, headers=ADMIN)
    assert r.status_code == 409 and "tvdb_pin" in r.json()["detail"]
    assert h.calls.searches == [("series", "x", None)]


def test_manual_match_returns_detail_and_survives_a_rematching_enrich(h: Harness) -> None:
    folder = h.db.upsert_folder(_dir(h, "Movies"), FolderType.MOVIES)
    wrong = _movie(h, folder, "Matrix")
    other = _movie(h, folder, "Heat")

    r = h.client.post(f"{BASE}/items/{wrong.id}/match", json={"provider": "tmdb", "provider_id": 603}, headers=ADMIN)

    assert r.status_code == 200
    assert r.json() == {"id": wrong.id, "title": "Matrix", "match_state": "manual", "tmdb_id": 603, "tvdb_id": None}
    assert h.calls.matches == [(wrong.id, "tmdb", 603)]

    def enrich_that_rematches(db: LibraryDB) -> None:
        # What a scan's enrich does to every item it may search for: `manual` and `nfo` are skipped.
        for item_id in (wrong.id, other.id):
            item = db.get_item(item_id)
            assert item is not None
            if item.match_state in (MatchState.MANUAL, MatchState.NFO):
                continue
            db.update_item(item_id, ItemUpdate(tmdb_id=9000 + item_id, match_state=MatchState.MATCHED))

    enrich_that_rematches(h.db)

    kept = h.db.get_item(wrong.id)
    rematched = h.db.get_item(other.id)
    assert kept is not None and (kept.match_state, kept.tmdb_id) == (MatchState.MANUAL, 603)
    assert rematched is not None and rematched.match_state is MatchState.MATCHED


def test_match_into_existing_item_returns_the_surviving_item(h: Harness) -> None:
    folder = h.db.upsert_folder(_dir(h, "Movies"), FolderType.MOVIES)
    dup = _movie(h, folder, "The Matrix 1999 Remux")
    target = _movie(h, folder, "The Matrix")
    h.db.update_item(target.id, ItemUpdate(tmdb_id=603, match_state=MatchState.MATCHED))

    r = h.client.post(f"{BASE}/items/{dup.id}/match", json={"provider": "tmdb", "provider_id": 603}, headers=ADMIN)

    assert r.status_code == 200
    assert r.json()["id"] == target.id
    assert h.db.get_item(dup.id) is None
    assert len(h.db.item_sources(target.id)) == 2


def test_match_checks_item_and_provider(h: Harness) -> None:
    folder = h.db.upsert_folder(_dir(h, "Movies"), FolderType.MOVIES)
    movie = _movie(h, folder, "Matrix")
    series, _ = h.db.get_or_create_series(title="Lost", fallback_key="lost")
    season, _ = h.db.get_or_create_season(series.id, 1)

    def post(item_id: int, provider: str) -> int:
        body = {"provider": provider, "provider_id": 1}
        return h.client.post(f"{BASE}/items/{item_id}/match", json=body, headers=ADMIN).status_code

    assert post(movie.id, "tvdb") == 422
    assert post(series.id, "tmdb") == 422
    assert post(season.id, "tvdb") == 422
    assert post(movie.id, "imdb") == 422
    assert post(99999, "tmdb") == 404
    assert h.calls.matches == []
    assert post(series.id, "tvdb") == 200
    assert h.calls.matches == [(series.id, "tvdb", 1)]


def test_unmatch_returns_detail_back_to_unmatched(h: Harness) -> None:
    folder = h.db.upsert_folder(_dir(h, "Movies"), FolderType.MOVIES)
    movie = _movie(h, folder, "Matrix")
    h.db.update_item(movie.id, ItemUpdate(tmdb_id=603, match_state=MatchState.MANUAL))

    r = h.client.delete(f"{BASE}/items/{movie.id}/match", headers=ADMIN)

    assert r.status_code == 200
    assert r.json()["match_state"] == "unmatched" and r.json()["tmdb_id"] is None
    assert h.calls.cleared == [movie.id]
    assert h.client.delete(f"{BASE}/items/99999/match", headers=ADMIN).status_code == 404


def test_match_errors_map_to_422_and_provider_errors_to_502(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = h.db.upsert_folder(_dir(h, "Movies"), FolderType.MOVIES)
    movie = _movie(h, folder, "Matrix")
    raised: list[Exception] = []

    def failing(*args: object, **kwargs: object) -> Item:
        raise raised[-1]

    monkeypatch.setattr(metadata, "apply_match", failing)
    monkeypatch.setattr(metadata, "clear_match", failing)
    body = {"provider": "tmdb", "provider_id": 424242}

    raised.append(metadata.MatchError("tmdb has no movie 424242"))
    r = h.client.post(f"{BASE}/items/{movie.id}/match", json=body, headers=ADMIN)
    assert (r.status_code, r.json()["detail"]) == (422, "tmdb has no movie 424242")
    assert h.client.delete(f"{BASE}/items/{movie.id}/match", headers=ADMIN).status_code == 422

    raised.append(ProviderAuthError("tmdb rejected the API key"))
    r = h.client.post(f"{BASE}/items/{movie.id}/match", json=body, headers=ADMIN)
    assert r.status_code == 502 and "rejected the API key" in r.json()["detail"]


# -- folders ----------------------------------------------------------------------


def test_list_folders_with_path_state_and_counts(h: Harness) -> None:
    movies = h.db.upsert_folder(_dir(h, "Movies"), FolderType.MOVIES)
    tv = h.db.upsert_folder(_dir(h, "TV"), FolderType.SERIES)
    h.db.set_folder_online(movies.id, True)
    h.db.set_folder_scanned(movies.id, now=1234.0)
    _movie(h, movies, "Matrix", "Matrix.mkv", "Matrix.1080p.mkv")
    _movie(h, movies, "Heat")

    r = h.client.get(f"{BASE}/folders", headers=ADMIN)

    assert r.status_code == 200
    assert r.json() == [
        {
            "id": movies.id,
            "path": str(h.media / "Movies"),
            "type": "movies",
            "online": True,
            "items": 2,
            "sources": 3,
            "missing": 0,
            "offline": 0,
            "last_scan_at": 1234.0,
        },
        {
            "id": tv.id,
            "path": str(h.media / "TV"),
            "type": "series",
            "online": tv.online,
            "items": 0,
            "sources": 0,
            "missing": 0,
            "offline": 0,
            "last_scan_at": None,
        },
    ]


def test_add_folder_writes_toml_syncs_and_requests_a_scan(h: Harness) -> None:
    path = _dir(h, "Movies")

    r = h.client.post(f"{BASE}/folders", json={"path": str(path), "type": "movies"}, headers=ADMIN)

    assert r.status_code == 200
    folder = h.db.get_folder_by_path(path)
    assert folder is not None
    assert r.json() == {
        "id": folder.id,
        "path": str(path),
        "type": "movies",
        "online": folder.online,
        "items": 0,
        "sources": 0,
        "missing": 0,
        "offline": 0,
        "last_scan_at": None,
    }
    text = h.config.read_text(encoding="utf-8")
    assert text.startswith('# my config\n[library]\ntmdb_api_key = "keep"\ntvdb_api_key = "keep"\n')
    assert _config_folders(h) == [{"path": str(path), "type": "movies"}]
    assert tomllib.loads(text)["server"] == {"username": "admin"}
    assert h.calls.synced == [[str(path)]]
    assert h.calls.scans == [False]

    tv = _dir(h, "TV")
    assert h.client.post(f"{BASE}/folders", json={"path": str(tv), "type": "series"}, headers=ADMIN).status_code == 200
    assert _config_folders(h) == [{"path": str(path), "type": "movies"}, {"path": str(tv), "type": "series"}]
    assert h.calls.scans == [False, False]


def test_add_folder_validates_path_and_type(h: Harness) -> None:
    file = h.media / "movie.mkv"
    file.write_bytes(b"x")
    existing = _dir(h, "Movies")
    h.client.post(f"{BASE}/folders", json={"path": str(existing), "type": "movies"}, headers=ADMIN)
    before = h.config.read_text(encoding="utf-8")

    def post(body: dict[str, str]) -> int:
        return h.client.post(f"{BASE}/folders", json=body, headers=ADMIN).status_code

    assert post({"path": str(h.media / "nope"), "type": "movies"}) == 422
    assert post({"path": str(file), "type": "movies"}) == 422
    assert post({"path": "relative/Movies", "type": "movies"}) == 422
    assert post({"path": str(_dir(h, "TV")), "type": "music"}) == 422
    assert post({"path": str(_dir(h, "TV"))}) == 422
    assert post({"path": f"{existing}/", "type": "series"}) == 409  # same folder after normalising
    assert h.config.read_text(encoding="utf-8") == before
    assert h.calls.scans == [False]


def test_config_write_refused_is_409_and_file_untouched(h: Harness) -> None:
    inline = f'[library]\nfolders = [{{ path = "{h.media}", type = "movies" }}]\n'
    h.config.write_text(inline, encoding="utf-8")
    reset_settings_cache()

    r = h.client.post(f"{BASE}/folders", json={"path": str(_dir(h, "TV")), "type": "series"}, headers=ADMIN)

    assert r.status_code == 409
    assert "maneki.toml not updated" in r.json()["detail"]
    assert h.config.read_text(encoding="utf-8") == inline
    assert h.calls.synced == [] and h.calls.scans == []
    assert h.db.list_folders() == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes read-only files")
def test_unwritable_config_is_409_and_file_untouched(h: Harness) -> None:
    before = h.config.read_text(encoding="utf-8")
    h.config.chmod(0o444)
    try:
        r = h.client.post(f"{BASE}/folders", json={"path": str(_dir(h, "TV")), "type": "series"}, headers=ADMIN)
    finally:
        h.config.chmod(0o644)

    assert r.status_code == 409
    assert "Permission denied" in r.json()["detail"]
    assert h.config.read_text(encoding="utf-8") == before
    assert h.calls.scans == []


def test_change_folder_type_rewrites_toml_and_requests_a_scan(h: Harness) -> None:
    path = _dir(h, "Shows")
    folder_id = h.client.post(f"{BASE}/folders", json={"path": str(path), "type": "movies"}, headers=ADMIN).json()["id"]

    r = h.client.patch(f"{BASE}/folders/{folder_id}", json={"type": "series"}, headers=ADMIN)

    assert r.status_code == 200
    assert r.json()["type"] == "series" and r.json()["id"] == folder_id
    assert _config_folders(h) == [{"path": str(path), "type": "series"}]
    folder = h.db.get_folder(folder_id)
    assert folder is not None and folder.type is FolderType.SERIES
    assert h.calls.scans == [False, False]  # incremental: the scanner re-resolves misfit links anyway

    # Same type again: nothing to write, nothing to rescan.
    assert h.client.patch(f"{BASE}/folders/{folder_id}", json={"type": "series"}, headers=ADMIN).status_code == 200
    assert h.calls.scans == [False, False]
    assert h.client.patch(f"{BASE}/folders/{folder_id}", json={"type": "music"}, headers=ADMIN).status_code == 422
    assert h.client.patch(f"{BASE}/folders/99999", json={"type": "movies"}, headers=ADMIN).status_code == 404


def test_change_type_of_folder_missing_from_config_is_409(h: Harness) -> None:
    stale = h.db.upsert_folder(_dir(h, "Old"), FolderType.MOVIES)
    r = h.client.patch(f"{BASE}/folders/{stale.id}", json={"type": "series"}, headers=ADMIN)
    assert r.status_code == 409
    assert _config_folders(h) == []
    assert h.calls.scans == []


def test_remove_folder_drops_config_sources_and_orphaned_items(h: Harness) -> None:
    keep_path, drop_path = _dir(h, "Keep"), _dir(h, "Drop")
    for path in (keep_path, drop_path):
        h.client.post(f"{BASE}/folders", json={"path": str(path), "type": "movies"}, headers=ADMIN)
    keep = h.db.get_folder_by_path(keep_path)
    drop = h.db.get_folder_by_path(drop_path)
    assert keep is not None and drop is not None
    only_dropped = _movie(h, drop, "Heat")
    both = _movie(h, keep, "Matrix")
    _movie(h, drop, "Matrix")

    r = h.client.delete(f"{BASE}/folders/{drop.id}", headers=ADMIN)

    assert r.status_code == 204
    assert _config_folders(h) == [{"path": str(keep_path), "type": "movies"}]
    assert [f.id for f in h.db.list_folders()] == [keep.id]
    assert h.db.get_item(only_dropped.id) is None
    assert [s.folder_id for s in h.db.item_sources(both.id)] == [keep.id]
    assert h.calls.synced[-1] == [str(keep_path)]
    assert h.calls.scans == [False, False, False]
    assert h.client.delete(f"{BASE}/folders/{drop.id}", headers=ADMIN).status_code == 404


def test_remove_folder_refused_by_config_writer_keeps_db(h: Harness) -> None:
    path = _dir(h, "Movies")
    folder = h.db.upsert_folder(path, FolderType.MOVIES)
    movie = _movie(h, folder, "Heat")
    inline = f'[library]\nfolders = [{{ path = "{path}", type = "movies" }}]\n'
    h.config.write_text(inline, encoding="utf-8")
    reset_settings_cache()

    r = h.client.delete(f"{BASE}/folders/{folder.id}", headers=ADMIN)

    assert r.status_code == 409
    assert h.config.read_text(encoding="utf-8") == inline
    assert h.db.get_folder(folder.id) is not None and h.db.get_item(movie.id) is not None


# -- cleanup ----------------------------------------------------------------------


def test_cleanup_missing_dry_run_counts_then_real_run_deletes_missing_only(h: Harness) -> None:
    here = h.db.upsert_folder(_dir(h, "Here"), FolderType.MOVIES)
    gone = h.db.upsert_folder(_dir(h, "Gone"), FolderType.MOVIES)
    away = h.db.upsert_folder(_dir(h, "Away"), FolderType.MOVIES)
    both = _movie(h, here, "Matrix")
    _movie(h, gone, "Matrix")
    lost = _movie(h, gone, "Heat")
    shelved = _movie(h, away, "Alien")
    h.db.set_folder_sources_state(gone.id, SourceState.MISSING)
    h.db.set_folder_sources_state(away.id, SourceState.OFFLINE)

    dry = h.client.post(f"{BASE}/cleanup/missing", params={"dry_run": "true"}, headers=ADMIN)
    default = h.client.post(f"{BASE}/cleanup/missing", headers=ADMIN)

    assert dry.status_code == 200 and dry.json() == {"sources": 2, "items": 1}
    assert default.json() == {"sources": 2, "items": 1}
    assert h.db.folder_counts(gone.id).sources == 2
    assert h.db.get_item(lost.id) is not None

    real = h.client.post(f"{BASE}/cleanup/missing", params={"dry_run": "false"}, headers=ADMIN)

    assert real.status_code == 200 and real.json() == {"sources": 2, "items": 1}
    assert h.db.folder_counts(gone.id).sources == 0
    assert h.db.get_item(lost.id) is None
    assert [s.folder_id for s in h.db.item_sources(both.id)] == [here.id]
    shelved_now = h.db.get_item(shelved.id)
    assert shelved_now is not None and shelved_now.kind is ItemKind.MOVIE
    assert h.db.folder_counts(away.id).offline == 1
    assert h.client.post(f"{BASE}/cleanup/missing", params={"dry_run": "false"}, headers=ADMIN).json() == {
        "sources": 0,
        "items": 0,
    }
