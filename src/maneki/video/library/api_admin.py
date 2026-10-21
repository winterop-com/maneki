"""Admin routes of the library API: fix match, folders and missing-media cleanup.

`build_library_admin_router` is included by the stage 4 router under
`/video/api/library`. Every route answers 403 unless the injected `is_admin`
says yes, and only these routes show absolute folder paths.

Folder changes go through `maneki.toml` (`[[library.folders]]`, the rest of the
file untouched), then the settings are reloaded, the DB folders are synced and
a scan is requested, so a new folder is indexed without a restart.

Errors: an unknown item or folder is 404; a season or episode, the wrong
provider for the kind, or a provider id the provider does not know
(`metadata.MatchError`) is 422; a provider that fails or rejects the key
(`ProviderError`, `ProviderAuthError`) is 502; a `maneki.toml` that cannot be
rewritten is 409.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict

from maneki.settings import write_library_folders
from maneki.video.library import metadata, scanner
from maneki.video.library.config import FolderConfig, LibrarySettings
from maneki.video.library.db import LibraryDB
from maneki.video.library.models import FolderType, Item, ItemKind, LibraryFolder
from maneki.video.library.providers.models import MatchCandidate, ProviderError, ProviderName

# Fix match searches TMDB for movies and TVDB for series (plan decision).
_PROVIDER_OF: dict[ItemKind, ProviderName] = {ItemKind.MOVIE: "tmdb", ItemKind.SERIES: "tvdb"}

# What a match search without the provider's key answers: the search cannot run, so it says why.
_NO_KEY: dict[ProviderName, str] = {
    "tmdb": (
        "No TMDB API key is set on this server. Add tmdb_api_key under [library] in maneki.toml "
        "(or MANEKI_TMDB_API_KEY) to search TMDB."
    ),
    "tvdb": (
        "No TVDB API key is set on this server. Add tvdb_api_key under [library] in maneki.toml "
        "(or MANEKI_TVDB_API_KEY), and tvdb_pin for a user-supported key, to search TVDB."
    ),
}


class FolderView(BaseModel):
    """One library folder on the admin folders screen, with its counts."""

    model_config = ConfigDict(frozen=True)

    id: int
    path: str
    type: FolderType
    online: bool
    items: int
    sources: int
    missing: int
    offline: int
    last_scan_at: float | None


class MatchRequest(BaseModel):
    """`POST /items/{id}/match` body: the provider record to pin the item to."""

    model_config = ConfigDict(frozen=True)

    provider: ProviderName
    provider_id: int


class FolderTypeChange(BaseModel):
    """`PATCH /folders/{id}` body."""

    model_config = ConfigDict(frozen=True)

    type: FolderType


class CleanupResult(BaseModel):
    """What `POST /cleanup/missing` deleted, or would delete on a dry run."""

    model_config = ConfigDict(frozen=True)

    sources: int
    items: int


def build_library_admin_router(
    *,
    db: LibraryDB,
    settings_provider: Callable[[], LibrarySettings],
    job_request_scan: Callable[[bool], bool],
    is_admin: Callable[[Request], bool],
    item_detail: Callable[[int, Request], BaseModel],
) -> APIRouter:
    """The stage 7 admin routes: match search and fix, folders, remove missing.

    `settings_provider` must return the reloaded settings after
    `write_library_folders` dropped the settings cache; `job_request_scan(full)`
    starts a background scan; `item_detail` renders `GET /items/{id}`.
    """

    def require_admin(request: Request) -> None:
        if not is_admin(request):
            raise HTTPException(status_code=403, detail="admin only")

    router = APIRouter(dependencies=[Depends(require_admin)])
    # One config edit at a time: each is a read-modify-write of maneki.toml.
    config_lock = threading.Lock()

    def item_or_404(item_id: int) -> Item:
        item = db.get_item(item_id)
        if item is None:
            raise HTTPException(status_code=404, detail=f"no library item {item_id}")
        return item

    def folder_or_404(folder_id: int) -> LibraryFolder:
        folder = db.get_folder(folder_id)
        if folder is None:
            raise HTTPException(status_code=404, detail=f"no library folder {folder_id}")
        return folder

    def view(folder: LibraryFolder) -> FolderView:
        counts = db.folder_counts(folder.id)
        return FolderView(
            id=folder.id,
            path=folder.path,
            type=folder.type,
            online=folder.online,
            items=counts.items,
            sources=counts.sources,
            missing=counts.missing,
            offline=counts.offline,
            last_scan_at=folder.last_scan_at,
        )

    def save_folders(folders: list[FolderConfig]) -> LibrarySettings:
        """Write `[[library.folders]]` and reload; 409 when the writer refuses, cannot write, or did not take.

        The writer refuses a hand-written inline `folders = [...]`. The reloaded
        folders are still compared with what was asked for: an environment
        override (`MANEKI_LIBRARY__FOLDERS`) wins over the file.
        """
        try:
            write_library_folders(folders)
        except (ValueError, OSError) as exc:
            raise HTTPException(status_code=409, detail=f"maneki.toml not updated: {exc}") from exc
        settings = settings_provider()
        if settings.folders != folders:
            raise HTTPException(
                status_code=409,
                detail="maneki.toml written, but the library folders come from somewhere else (environment?)",
            )
        return settings

    def sync(settings: LibrarySettings) -> None:
        scanner.sync_folders(db, settings)

    def synced_folder(path: Path) -> LibraryFolder:
        folder = db.get_folder_by_path(path)
        if folder is None:
            raise HTTPException(status_code=500, detail=f"{path} is configured but was not synced into the library")
        return folder

    # -- fix match ----------------------------------------------------------------

    @router.get("/match/search", response_model=list[MatchCandidate])
    def match_search(
        kind: Literal["movie", "series"],
        q: str = Query(min_length=1),
        year: int | None = None,
    ) -> list[MatchCandidate]:
        """Provider candidates for a title: TMDB for movies, TVDB for series; 409 without that provider's key."""
        settings = settings_provider()
        if kind == "movie" and not settings.has_tmdb_key:
            raise HTTPException(status_code=409, detail=_NO_KEY["tmdb"])
        if kind == "series" and not settings.has_tvdb_key:
            raise HTTPException(status_code=409, detail=_NO_KEY["tvdb"])
        try:
            return metadata.search_candidates(settings, kind, q.strip(), year)
        except ProviderError as exc:
            raise HTTPException(status_code=502, detail=f"metadata provider failed: {exc}") from exc

    @router.post("/items/{item_id}/match", response_model=None)
    def match_item(item_id: int, body: MatchRequest, request: Request) -> BaseModel:
        """Pin a movie or series to a provider record (`manual`); answers the surviving item after a merge."""
        item = item_or_404(item_id)
        provider = _PROVIDER_OF.get(item.kind)
        if provider is None:
            raise HTTPException(
                status_code=422, detail=f"only movies and series can be matched, not a {item.kind.value}"
            )
        if body.provider != provider:
            raise HTTPException(status_code=422, detail=f"a {item.kind.value} is matched against {provider}")
        try:
            matched = metadata.apply_match(db, settings_provider(), item_id, body.provider, body.provider_id)
        except metadata.MatchError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except ProviderError as exc:
            raise HTTPException(status_code=502, detail=f"metadata provider failed: {exc}") from exc
        return item_detail(matched.id, request)

    @router.delete("/items/{item_id}/match", response_model=None)
    def unmatch_item(item_id: int, request: Request) -> BaseModel:
        """Back to `unmatched`, with the parsed title and fallback key."""
        item_or_404(item_id)
        try:
            cleared = metadata.clear_match(db, item_id)
        except metadata.MatchError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return item_detail(cleared.id, request)

    # -- folders ------------------------------------------------------------------

    @router.get("/folders", response_model=list[FolderView])
    def list_folders() -> list[FolderView]:
        """Every folder in the library DB, with online state and counts."""
        return [view(folder) for folder in db.list_folders()]

    @router.post("/folders", response_model=FolderView)
    def add_folder(body: FolderConfig) -> FolderView:
        """Add a folder to `maneki.toml`, sync it into the DB and request a scan."""
        if not body.path.is_dir():
            raise HTTPException(status_code=422, detail=f"{body.path} does not exist or is not a directory")
        with config_lock:
            current = settings_provider().folders
            if any(f.path == body.path for f in current):
                raise HTTPException(status_code=409, detail=f"{body.path} is already a library folder")
            sync(save_folders([*current, body]))
            folder = synced_folder(body.path)
        job_request_scan(False)
        return view(folder)

    @router.patch("/folders/{folder_id}", response_model=FolderView)
    def change_folder_type(folder_id: int, body: FolderTypeChange) -> FolderView:
        """Change a folder's type; the scan it requests re-resolves the files of the folder under the new type.

        An incremental scan is enough: the scanner re-resolves every file whose
        links do not fit its folder's type, changed or not, so nothing is re-read.
        """
        folder = folder_or_404(folder_id)
        path = Path(folder.path)
        with config_lock:
            current = settings_provider().folders
            index = next((i for i, f in enumerate(current) if f.path == path), None)
            if index is None:
                raise HTTPException(status_code=409, detail=f"{path} is not in maneki.toml; add it again")
            if current[index].type is body.type and folder.type is body.type:
                return view(folder)
            updated = list(current)
            updated[index] = FolderConfig(path=path, type=body.type)
            sync(save_folders(updated))
            folder = synced_folder(path)
        job_request_scan(False)
        return view(folder)

    @router.delete("/folders/{folder_id}", status_code=204)
    def remove_folder(folder_id: int) -> Response:
        """Drop a folder from `maneki.toml` and the DB, with its sources and the items left without one."""
        folder = folder_or_404(folder_id)
        path = Path(folder.path)
        with config_lock:
            settings = settings_provider()
            remaining = [f for f in settings.folders if f.path != path]
            if len(remaining) != len(settings.folders):
                settings = save_folders(remaining)
            db.remove_folder(folder_id)
            sync(settings)
        job_request_scan(False)
        return Response(status_code=204)

    # -- cleanup ------------------------------------------------------------------

    @router.post("/cleanup/missing", response_model=CleanupResult)
    def cleanup_missing(dry_run: bool = True) -> CleanupResult:
        """Delete `missing` sources and the items left without any; offline sources stay."""
        sources, items = db.remove_missing(dry_run=dry_run)
        return CleanupResult(sources=sources, items=items)

    return router
