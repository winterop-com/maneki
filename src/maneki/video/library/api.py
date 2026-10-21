"""`/video/api/library/*`: the movie and series library over HTTP.

Listings, detail, search and progress read `library.db` only: nothing here
touches a media file except artwork serving, playback and subtitles, which stat
the one file they serve. HTTP shapes follow the library API contract; the DB's
listing rows (`ItemCardRow`, `EpisodeRow`, `SeasonRow`, `ItemDetailData`) are
mapped to them here, so no absolute disk path ever leaves the server: a source
shows its folder's last path component and its file's base name.

Playback goes through the video app's HLS pipeline under the session key
`lib-<source id>-<content digest>`. A source whose file is gone answers 409 and is marked
`missing`, the manifest included; there is no fall-through to another source,
the client offers one.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from collections.abc import Awaitable, Callable
from pathlib import Path, PurePath
from typing import Any, Literal, Protocol

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from maneki.video.library.artwork import ARTWORK_WIDTHS, ArtworkSize, artwork_path
from maneki.video.library.config import LibrarySettings, artwork_dir
from maneki.video.library.db import LibraryDB
from maneki.video.library.job import LibraryJob, ScanStatus
from maneki.video.library.models import (
    EpisodeRow,
    Item,
    ItemCardRow,
    ItemDetailData,
    ItemKind,
    ItemProgress,
    LibraryFolder,
    MatchState,
    SeasonRow,
    Source,
    SourceState,
)
from maneki.video.serve.hls import HLSManager, OnDemandHLS
from maneki.video.serve.sources import LocalSource
from maneki.video.serve.subtitles import SubtitleCache
from maneki.video.serve.transcode import FFmpegNotFoundError, assert_ffmpeg_available

# Artwork fields are paths from the server root; the client adds `size` and the media token.
ARTWORK_URL_BASE = "/video/api/library/artwork"
# Every list the home page shows is capped at this many entries.
HOME_ROW_LIMIT = 20
MAX_PAGE_LIMIT = 500
# Artwork keys are content-addressed (sha1 hex), so a rendition never changes under its URL.
_ARTWORK_CACHE_CONTROL = "public, max-age=31536000, immutable"
_ARTWORK_KEY = re.compile(r"^[0-9a-f]{1,64}$")
_NOT_CONNECTED = "This source is not connected."


def _absent(value: object) -> bool:
    return value is None


# -- HTTP shapes --------------------------------------------------------------


class Progress(BaseModel):
    """Where the reading user stopped in a movie or episode."""

    model_config = ConfigDict(frozen=True)

    position_s: float
    duration_s: float | None
    finished: bool
    updated_at: float


class ItemCard(BaseModel):
    """A movie or series in grids and rows. Series carry episode counts; movies carry progress."""

    model_config = ConfigDict(frozen=True)

    id: int
    kind: Literal["movie", "series"]
    title: str
    year: int | None
    poster_url: str | None
    connected: bool
    added_at: float
    progress: Progress | None
    episode_count: int | None = Field(default=None, exclude_if=_absent)
    unwatched_count: int | None = Field(default=None, exclude_if=_absent)


class SeasonCard(BaseModel):
    """A season of a series with its counts."""

    model_config = ConfigDict(frozen=True)

    id: int
    series_id: int
    season_no: int
    title: str
    poster_url: str | None
    episode_count: int
    connected_count: int
    watched_count: int


class EpisodeCard(BaseModel):
    """An episode with its season and series."""

    model_config = ConfigDict(frozen=True)

    id: int
    series_id: int
    series_title: str
    season_id: int
    season_no: int
    episode_no: int
    title: str
    still_url: str | None
    air_date: str | None
    runtime_s: int | None
    connected: bool
    progress: Progress | None


class SourceView(BaseModel):
    """One file an item plays from, by display names only."""

    model_config = ConfigDict(frozen=True)

    id: int
    state: SourceState
    is_default: bool
    folder_name: str
    file_name: str
    width: int | None
    height: int | None
    video_codec: str | None
    audio_codecs: list[str]
    bitrate: int | None
    size: int
    duration_s: float | None


class CreditView(BaseModel):
    """A cast or crew entry."""

    model_config = ConfigDict(frozen=True)

    person: str
    role: Literal["cast", "director", "writer"]
    character: str | None
    profile_url: str | None


class SeriesRef(BaseModel):
    """The series a season or episode belongs to."""

    model_config = ConfigDict(frozen=True)

    id: int
    title: str


class SeasonRef(BaseModel):
    """The season an episode belongs to."""

    model_config = ConfigDict(frozen=True)

    id: int
    season_no: int


class ItemDetail(BaseModel):
    """Everything the detail page shows about one item."""

    model_config = ConfigDict(frozen=True)

    id: int
    kind: ItemKind
    title: str
    original_title: str | None
    year: int | None
    overview: str | None
    genres: list[str]
    rating: float | None
    runtime_s: int | None
    poster_url: str | None
    backdrop_url: str | None
    still_url: str | None
    tmdb_id: int | None
    tvdb_id: int | None
    imdb_id: str | None
    match_state: MatchState
    connected: bool
    added_at: float
    progress: Progress | None
    credits: list[CreditView]
    sources: list[SourceView]
    default_source_id: int | None
    series: SeriesRef | None
    season: SeasonRef | None
    season_no: int | None
    episode_no: int | None
    air_date: str | None
    next_episode: EpisodeCard | None


class ItemCardPage(BaseModel):
    """One page of the movies or series grid."""

    model_config = ConfigDict(frozen=True)

    items: list[ItemCard]
    total: int
    offset: int
    limit: int


class HomeView(BaseModel):
    """The library home rows; an episode in `continue_watching` is the entry with `episode_no`."""

    model_config = ConfigDict(frozen=True)

    continue_watching: list[ItemCard | EpisodeCard]
    recent_movies: list[ItemCard]
    recent_episodes: list[EpisodeCard]


class SearchView(BaseModel):
    """Search hits by kind."""

    model_config = ConfigDict(frozen=True)

    movies: list[ItemCard]
    series: list[ItemCard]
    episodes: list[EpisodeCard]


class KeysView(BaseModel):
    """Which provider keys are configured (never the keys)."""

    model_config = ConfigDict(frozen=True)

    tmdb: bool
    tvdb: bool


class FolderStates(BaseModel):
    """How many library folders are reachable."""

    model_config = ConfigDict(frozen=True)

    online: int
    offline: int


class StatusView(BaseModel):
    """`GET /status`: scan progress, provider keys and folder reachability."""

    model_config = ConfigDict(frozen=True)

    scan: ScanStatus
    keys: KeysView
    folders: FolderStates


class ScanStarted(BaseModel):
    """`POST /scan`: whether a run started (false while one is running)."""

    model_config = ConfigDict(frozen=True)

    started: bool


class ProgressUpdate(BaseModel):
    """A player reporting where it is in a library item."""

    position_s: float = Field(ge=0)
    duration_s: float | None = Field(default=None, ge=0)
    source_id: int | None = None
    # True marks the item watched; anything else leaves it to the tail rule.
    finished: bool | None = None


# -- mapping ------------------------------------------------------------------


def artwork_url(key: str | None) -> str | None:
    """The artwork route path of an artwork key, or None."""
    return f"{ARTWORK_URL_BASE}/{key}" if key else None


def _progress(progress: ItemProgress | None) -> Progress | None:
    if progress is None:
        return None
    return Progress(
        position_s=progress.position_s,
        duration_s=progress.duration_s,
        finished=progress.finished,
        updated_at=progress.updated_at,
    )


def _item_card(row: ItemCardRow) -> ItemCard:
    item = row.item
    series = item.kind == ItemKind.SERIES
    return ItemCard(
        id=item.id,
        kind="series" if series else "movie",
        title=item.title,
        year=item.year,
        poster_url=artwork_url(item.poster),
        connected=item.connected,
        added_at=item.added_at,
        progress=None if series else _progress(row.progress),
        episode_count=(row.episode_count or 0) if series else None,
        unwatched_count=(row.unwatched_count or 0) if series else None,
    )


def _season_card(row: SeasonRow) -> SeasonCard:
    item = row.item
    return SeasonCard(
        id=item.id,
        series_id=item.parent_id or 0,
        season_no=item.season_no or 0,
        title=item.title,
        poster_url=artwork_url(item.poster),
        episode_count=row.episode_count,
        connected_count=row.connected_count,
        watched_count=row.watched_count,
    )


def _episode_card(row: EpisodeRow) -> EpisodeCard:
    item = row.item
    return EpisodeCard(
        id=item.id,
        series_id=row.series_id,
        series_title=row.series_title,
        season_id=row.season_id,
        season_no=item.season_no or 0,
        episode_no=item.episode_no or 0,
        title=item.title,
        still_url=artwork_url(item.still),
        air_date=item.air_date,
        runtime_s=item.runtime_s,
        connected=item.connected,
        progress=_progress(row.progress),
    )


def _source_view(source: Source, folder: LibraryFolder | None, default_id: int | None) -> SourceView:
    return SourceView(
        id=source.id,
        state=source.state,
        is_default=source.id == default_id,
        folder_name=PurePath(folder.path).name if folder is not None else "",
        file_name=PurePath(source.rel_path).name,
        width=source.width,
        height=source.height,
        video_codec=source.video_codec,
        audio_codecs=source.audio_codecs,
        bitrate=source.bitrate,
        size=source.size,
        duration_s=source.duration_s,
    )


def _series_ref(item: Item | None) -> SeriesRef | None:
    return SeriesRef(id=item.id, title=item.title) if item is not None else None


def _season_ref(item: Item | None) -> SeasonRef | None:
    return SeasonRef(id=item.id, season_no=item.season_no or 0) if item is not None else None


def item_detail_view(data: ItemDetailData) -> ItemDetail:
    """The `ItemDetail` HTTP shape of one item's detail read."""
    item = data.item
    return ItemDetail(
        id=item.id,
        kind=item.kind,
        title=item.title,
        original_title=item.original_title,
        year=item.year,
        overview=item.overview,
        genres=item.genres,
        rating=item.rating,
        runtime_s=item.runtime_s,
        poster_url=artwork_url(item.poster),
        backdrop_url=artwork_url(item.backdrop),
        still_url=artwork_url(item.still),
        tmdb_id=item.tmdb_id,
        tvdb_id=item.tvdb_id,
        imdb_id=item.imdb_id,
        match_state=item.match_state,
        connected=item.connected,
        added_at=item.added_at,
        progress=_progress(data.progress),
        credits=[
            CreditView(person=c.person, role=c.role.value, character=c.character, profile_url=artwork_url(c.profile))
            for c in data.credits
        ],
        sources=[_source_view(s, data.folders.get(s.folder_id), data.default_source_id) for s in data.sources],
        default_source_id=data.default_source_id,
        series=_series_ref(data.series),
        season=_season_ref(data.season),
        season_no=item.season_no if item.kind in (ItemKind.SEASON, ItemKind.EPISODE) else None,
        episode_no=item.episode_no if item.kind == ItemKind.EPISODE else None,
        air_date=item.air_date,
        next_episode=_episode_card(data.next_episode) if data.next_episode is not None else None,
    )


def library_session_key(source: Source) -> str:
    """HLS session and subtitle cache key of a source: `lib-<id>-<content digest>`.

    The digest of the fingerprint keeps segments transcoded from an earlier file
    (replaced in place, or a reused id in a rebuilt DB) from being served for this one.
    """
    digest = hashlib.sha1(source.fingerprint.encode("utf-8"), usedforsecurity=False).hexdigest()[:12]
    return f"lib-{source.id}-{digest}"


def mark_source_missing(db: LibraryDB, source_id: int, *, now: float | None = None) -> None:
    """Mark one source `missing` (its file is gone) and refresh `connected` on its items.

    `LibraryDB` has no single-source state write yet (see the stage 4 report); this
    joins its transaction the way its own writers do.
    """
    with db._tx() as conn:
        conn.execute(
            "UPDATE source SET state = 'missing', missing_since = COALESCE(missing_since, ?) "
            "WHERE id = ? AND state != 'missing'",
            (time.time() if now is None else now, source_id),
        )
        db.refresh_connected([item.id for item in db.source_items(source_id)])


def _stat(file: Path, folder: Path) -> tuple[bool, bool]:
    """(file is there, folder is there): one stat each, run off the event loop."""
    if file.is_file():
        return True, True
    return False, folder.is_dir()


# -- router -------------------------------------------------------------------


class HlsResponder(Protocol):
    """The video app's `_hls_response`."""

    def __call__(
        self, session: OnDemandHLS, filename: str, request: Request, *, seg_query: str = ""
    ) -> Awaitable[Response]: ...


def build_library_router(
    *,
    db: LibraryDB,
    job: LibraryJob,
    hls_manager: HLSManager,
    hls_response: HlsResponder,
    media_token_query: Callable[[Request], str],
    subtitle_cache: SubtitleCache,
    subtitle_tracks: Callable[[Path, str], list[dict[str, object]]],
    subtitle_file: Callable[[SubtitleCache, str, Path, str], Awaitable[Response]],
    is_admin: Callable[[Request], bool],
    current_user: Callable[[Request], str],
    settings_provider: Callable[[], LibrarySettings] | None = None,
) -> APIRouter:
    """The stage 4 library routes, to mount under the video app's `/api/library`.

    The callables are the video app's own: the HLS pipeline's response, the
    media-token query its manifests stamp on segments, its subtitle helpers,
    its admin rule and its per-request user. `settings_provider` defaults to the
    job's settings.
    """
    router = APIRouter()
    settings = settings_provider or job.settings

    def _item(item_id: int, *kinds: ItemKind) -> Item:
        item = db.get_item(item_id)
        if item is None or (kinds and item.kind not in kinds):
            raise HTTPException(status_code=404, detail=f"library item {item_id} not found")
        return item

    # -- browse ---------------------------------------------------------------

    @router.get("/status")
    def status() -> StatusView:
        """Scan progress, which provider keys are set, and how many folders are reachable."""
        current = settings()
        folders = db.list_folders()
        online = sum(1 for f in folders if f.online)
        return StatusView(
            scan=job.status(),
            keys=KeysView(tmdb=current.has_tmdb_key, tvdb=current.has_tvdb_key),
            folders=FolderStates(online=online, offline=len(folders) - online),
        )

    @router.get("/home")
    def home(request: Request) -> HomeView:
        """Continue watching (unfinished, newest first), recently added movies and episodes."""
        user = current_user(request)
        return HomeView(
            continue_watching=[
                _episode_card(row) if isinstance(row, EpisodeRow) else _item_card(row)
                for row in db.continue_watching(user, limit=HOME_ROW_LIMIT)
            ],
            recent_movies=[_item_card(r) for r in db.recent_movies(limit=HOME_ROW_LIMIT, user=user)],
            recent_episodes=[_episode_card(r) for r in db.recent_episodes(limit=HOME_ROW_LIMIT, user=user)],
        )

    def _page(
        kind: ItemKind,
        request: Request,
        sort: Literal["title", "year", "added"],
        order: Literal["asc", "desc"],
        genre: str | None,
        connected: bool | None,
        offset: int,
        limit: int,
    ) -> ItemCardPage:
        page = db.list_items(
            kind,
            user=current_user(request),
            sort=sort,
            order=order,
            genre=genre or None,
            connected_only=connected is True,
            offset=offset,
            limit=limit,
        )
        return ItemCardPage(
            items=[_item_card(r) for r in page.items], total=page.total, offset=page.offset, limit=page.limit
        )

    @router.get("/movies")
    def movies(
        request: Request,
        sort: Literal["title", "year", "added"] = "title",
        order: Literal["asc", "desc"] = "asc",
        genre: str | None = None,
        connected: bool | None = None,
        offset: int = Query(0, ge=0),
        limit: int = Query(60, ge=0, le=MAX_PAGE_LIMIT),
    ) -> ItemCardPage:
        """One page of movies; `connected=true` keeps only those with a connected source."""
        return _page(ItemKind.MOVIE, request, sort, order, genre, connected, offset, limit)

    @router.get("/series")
    def series(
        request: Request,
        sort: Literal["title", "year", "added"] = "title",
        order: Literal["asc", "desc"] = "asc",
        genre: str | None = None,
        connected: bool | None = None,
        offset: int = Query(0, ge=0),
        limit: int = Query(60, ge=0, le=MAX_PAGE_LIMIT),
    ) -> ItemCardPage:
        """One page of series, with episode and unwatched counts."""
        return _page(ItemKind.SERIES, request, sort, order, genre, connected, offset, limit)

    @router.get("/genres")
    def genres(kind: Literal["movie", "series"] = "movie") -> list[str]:
        """Distinct genres of the movies or the series."""
        return db.genres(ItemKind(kind))

    @router.get("/items/{item_id}")
    def item_detail(item_id: int, request: Request) -> ItemDetail:
        """A movie, series, season or episode with credits, sources (default first) and progress."""
        data = db.item_detail(item_id, user=current_user(request))
        if data is None:
            raise HTTPException(status_code=404, detail=f"library item {item_id} not found")
        return item_detail_view(data)

    @router.get("/series/{series_id}/seasons")
    def seasons(series_id: int, request: Request) -> list[SeasonCard]:
        """Seasons of a series by number."""
        _item(series_id, ItemKind.SERIES)
        return [_season_card(r) for r in db.seasons(series_id, user=current_user(request))]

    @router.get("/seasons/{season_id}/episodes")
    def episodes(season_id: int, request: Request) -> list[EpisodeCard]:
        """Episodes of a season by number."""
        _item(season_id, ItemKind.SEASON)
        return [_episode_card(r) for r in db.episodes(season_id, user=current_user(request))]

    @router.get("/search")
    def search(request: Request, q: str = "", limit: int = Query(20, ge=1, le=100)) -> SearchView:
        """Full-text search over titles, overviews and cast, by kind."""
        hits = db.search(q, user=current_user(request), limit=limit)
        return SearchView(
            movies=[_item_card(r) for r in hits.movies],
            series=[_item_card(r) for r in hits.series],
            episodes=[_episode_card(r) for r in hits.episodes],
        )

    @router.get("/artwork/{key}")
    def artwork(key: str, size: ArtworkSize = "grid") -> FileResponse:
        """One cached artwork rendition as JPEG; 404 when it was never fetched."""
        if not _ARTWORK_KEY.fullmatch(key) or size not in ARTWORK_WIDTHS:
            raise HTTPException(status_code=404, detail="no such artwork")
        path = artwork_path(artwork_dir(settings()), key, size)
        if not path.is_file():
            raise HTTPException(status_code=404, detail="no such artwork")
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": _ARTWORK_CACHE_CONTROL})

    # -- progress -------------------------------------------------------------

    @router.get("/items/{item_id}/progress")
    def get_progress(item_id: int, request: Request) -> Progress:
        """Where this user stopped; never started reads as position 0."""
        _item(item_id, ItemKind.MOVIE, ItemKind.EPISODE)
        saved = _progress(db.get_progress(current_user(request), item_id))
        return saved or Progress(position_s=0.0, duration_s=None, finished=False, updated_at=0.0)

    @router.put("/items/{item_id}/progress")
    def put_progress(item_id: int, update: ProgressUpdate, request: Request) -> Progress:
        """Record the position; `finished: true` marks it watched, else the tail rule decides."""
        _item(item_id, ItemKind.MOVIE, ItemKind.EPISODE)
        if update.source_id is not None and all(s.id != update.source_id for s in db.item_sources(item_id)):
            raise HTTPException(status_code=422, detail=f"source {update.source_id} is not a source of this item")
        saved = db.put_progress(
            current_user(request),
            item_id,
            update.position_s,
            duration_s=update.duration_s,
            source_id=update.source_id,
            finished=True if update.finished else None,
        )
        result = _progress(saved)
        assert result is not None
        return result

    @router.delete("/items/{item_id}/progress", status_code=204)
    def delete_progress(item_id: int, request: Request) -> None:
        """Forget the position, so the item starts from the beginning."""
        _item(item_id, ItemKind.MOVIE, ItemKind.EPISODE)
        db.delete_progress(current_user(request), item_id)

    # -- playback -------------------------------------------------------------

    async def _playable(source_id: int) -> tuple[Source, Path]:
        """The source and its file, after a stat; 409 (and `missing`) when the file is gone."""
        source = db.get_source(source_id)
        if source is None:
            raise HTTPException(status_code=404, detail=f"source {source_id} not found")
        folder = db.get_folder(source.folder_id)
        if source.state != SourceState.CONNECTED or folder is None or not folder.online:
            raise HTTPException(status_code=409, detail=_NOT_CONNECTED)
        root = Path(folder.path)
        path = root / source.rel_path
        file_there, folder_there = await asyncio.to_thread(_stat, path, root)
        if not file_there:
            # The folder still there means the file went; a vanished folder is the mount
            # poller's to flip offline, never `missing`.
            if folder_there:
                await asyncio.to_thread(mark_source_missing, db, source_id)
            hls_manager.drop(library_session_key(source))
            raise HTTPException(status_code=409, detail=_NOT_CONNECTED)
        return source, path

    @router.get("/sources/{source_id}/hls/{filename}")
    async def hls_file(source_id: int, filename: str, request: Request) -> Response:
        """HLS manifest or segment of one source, through the video app's pipeline."""
        if "/" in filename or filename.startswith("."):
            raise HTTPException(status_code=400, detail="invalid filename")
        source, path = await _playable(source_id)
        try:
            assert_ffmpeg_available()
        except FFmpegNotFoundError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        duration = source.duration_s
        if duration is None or duration <= 0:
            raise HTTPException(status_code=503, detail="cannot determine video duration for HLS")
        key = library_session_key(source)
        existing = hls_manager.get(key)
        if existing is not None and existing.source != LocalSource(path=path):
            # The source was re-attached under another path since the session started.
            hls_manager.drop(key)
        session = hls_manager.get_or_create(key, path, duration)
        return await hls_response(session, filename, request, seg_query=media_token_query(request))

    @router.delete("/sources/{source_id}/session")
    def cancel_session(source_id: int) -> dict[str, int]:
        """Cancel in-flight HLS prefetch for the source (the player closed or paused)."""
        source = db.get_source(source_id)
        session = hls_manager.get(library_session_key(source)) if source is not None else None
        if session is None:
            return {"cancelled": 0}
        return {"cancelled": session.cancel_prefetch()}

    @router.get("/sources/{source_id}/subtitles")
    async def list_subtitles(source_id: int) -> list[dict[str, Any]]:
        """Sidecar and embedded text tracks of the source, as `/video/api/videos/{id}/subtitles`."""
        _, path = await _playable(source_id)
        return await asyncio.to_thread(subtitle_tracks, path, f"/api/library/sources/{source_id}/subtitles")

    @router.get("/sources/{source_id}/subtitles/{key}")
    async def subtitle(source_id: int, key: str) -> Response:
        """One subtitle track of the source as WebVTT."""
        source, path = await _playable(source_id)
        return await subtitle_file(subtitle_cache, library_session_key(source), path, key)

    # -- admin ----------------------------------------------------------------

    @router.post("/scan", status_code=202)
    def scan(request: Request, full: bool = False) -> ScanStarted:
        """Start a rescan of every folder (admin); `started` is false while one is running."""
        if not is_admin(request):
            raise HTTPException(status_code=403, detail="only an admin can rescan the library")
        return ScanStarted(started=job.request_scan(full))

    return router
