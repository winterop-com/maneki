"""Domain models of the movie and series library.

Rows of `library.db` come back as these frozen Pydantic models; the API layer
turns them into its own response shapes. The listing results (`ItemCardRow`,
`EpisodeRow`, ...) carry what one query gathered so a page is one round trip.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

# (phase, done, total): how the scanner and the matcher report as they go. The
# phases are those of the job's `ScanStatus` (`walking`, `probing`, `matching`, `artwork`).
type Progress = Callable[[str, int, int], None]


class ItemKind(StrEnum):
    """What a library item is."""

    MOVIE = "movie"
    SERIES = "series"
    SEASON = "season"
    EPISODE = "episode"


class SourceState(StrEnum):
    """Whether a source file can be played right now."""

    CONNECTED = "connected"  # seen in the last scan of an online folder
    MISSING = "missing"  # folder online, file gone
    OFFLINE = "offline"  # folder (volume) not reachable


class MatchState(StrEnum):
    """How an item got its identity and metadata."""

    UNMATCHED = "unmatched"  # grouped by fallback key only
    MATCHED = "matched"  # provider search accepted a result
    NFO = "nfo"  # provider id pinned by a sidecar .nfo
    MANUAL = "manual"  # fixed by an admin; scans never override it


class FolderType(StrEnum):
    """What a configured folder holds."""

    MOVIES = "movies"
    SERIES = "series"


class CreditRole(StrEnum):
    """A person's part in an item."""

    CAST = "cast"
    DIRECTOR = "director"
    WRITER = "writer"


class LibraryFolder(BaseModel):
    """One indexed folder (`folder` row)."""

    model_config = ConfigDict(frozen=True)

    id: int
    path: str
    type: FolderType
    online: bool
    last_scan_at: float | None = None
    last_online_at: float | None = None


class Item(BaseModel):
    """One movie, series, season or episode (`item` row)."""

    model_config = ConfigDict(frozen=True)

    id: int
    kind: ItemKind
    parent_id: int | None = None
    title: str
    sort_title: str
    original_title: str | None = None
    year: int | None = None
    overview: str | None = None
    tmdb_id: int | None = None
    tvdb_id: int | None = None
    imdb_id: str | None = None
    season_no: int | None = None
    episode_no: int | None = None
    air_date: str | None = None
    runtime_s: int | None = None
    genres: list[str] = Field(default_factory=list)
    rating: float | None = None
    poster: str | None = None
    backdrop: str | None = None
    still: str | None = None
    match_state: MatchState = MatchState.UNMATCHED
    fallback_key: str | None = None
    connected: bool = False
    added_at: float
    updated_at: float
    metadata_at: float | None = None


class SourceProbe(BaseModel):
    """What ffprobe told about a source file; every field optional."""

    model_config = ConfigDict(frozen=True)

    duration_s: float | None = None
    width: int | None = None
    height: int | None = None
    video_codec: str | None = None
    audio_codecs: list[str] = Field(default_factory=list)
    bitrate: int | None = None
    subtitles: list[dict[str, Any]] = Field(default_factory=list)


class Source(BaseModel):
    """One physical media file (`source` row)."""

    model_config = ConfigDict(frozen=True)

    id: int
    folder_id: int
    rel_path: str
    size: int
    mtime: float
    fingerprint: str
    state: SourceState
    duration_s: float | None = None
    width: int | None = None
    height: int | None = None
    video_codec: str | None = None
    audio_codecs: list[str] = Field(default_factory=list)
    bitrate: int | None = None
    subtitles: list[dict[str, Any]] = Field(default_factory=list)
    first_seen_at: float
    last_seen_at: float
    missing_since: float | None = None


class Credit(BaseModel):
    """One cast or crew entry of an item (`credit` row)."""

    model_config = ConfigDict(frozen=True)

    person: str
    role: CreditRole
    character: str | None = None
    ord: int = 0
    profile: str | None = None  # artwork key of the person's photo


class ItemProgress(BaseModel):
    """Where one user stopped in one movie or episode (`user_progress` row)."""

    model_config = ConfigDict(frozen=True)

    user: str
    item_id: int
    position_s: float
    duration_s: float | None = None
    finished: bool = False
    last_source_id: int | None = None
    updated_at: float


class ItemUpdate(BaseModel):
    """Metadata fields to change on an item; only the fields that are set are written."""

    model_config = ConfigDict(frozen=True)

    title: str | None = None
    sort_title: str | None = None
    original_title: str | None = None
    year: int | None = None
    overview: str | None = None
    tmdb_id: int | None = None
    tvdb_id: int | None = None
    imdb_id: str | None = None
    air_date: str | None = None
    runtime_s: int | None = None
    genres: list[str] | None = None
    rating: float | None = None
    poster: str | None = None
    backdrop: str | None = None
    still: str | None = None
    match_state: MatchState | None = None
    fallback_key: str | None = None
    metadata_at: float | None = None


# -- listing results ----------------------------------------------------------


class ItemCardRow(BaseModel):
    """A movie or series for grids and rows, with the reading user's progress or counts."""

    model_config = ConfigDict(frozen=True)

    item: Item
    progress: ItemProgress | None = None  # movie only
    episode_count: int | None = None  # series only
    unwatched_count: int | None = None  # series only


class SeasonRow(BaseModel):
    """A season of a series with its episode counts."""

    model_config = ConfigDict(frozen=True)

    item: Item
    episode_count: int
    connected_count: int
    watched_count: int


class EpisodeRow(BaseModel):
    """An episode with the ids and title of its season and series."""

    model_config = ConfigDict(frozen=True)

    item: Item
    series_id: int
    series_title: str
    season_id: int
    progress: ItemProgress | None = None


class ItemPage(BaseModel):
    """One page of a movies or series listing."""

    model_config = ConfigDict(frozen=True)

    items: list[ItemCardRow]
    total: int
    offset: int
    limit: int


class SearchResults(BaseModel):
    """Full-text search hits grouped by kind, best match first."""

    model_config = ConfigDict(frozen=True)

    movies: list[ItemCardRow] = Field(default_factory=list)
    series: list[ItemCardRow] = Field(default_factory=list)
    episodes: list[EpisodeRow] = Field(default_factory=list)


class ItemDetailData(BaseModel):
    """Everything the detail page shows about one item, from one DB read."""

    model_config = ConfigDict(frozen=True)

    item: Item
    credits: list[Credit]
    sources: list[Source]  # ranked: default first, then other connected, then the rest
    default_source_id: int | None
    folders: dict[int, LibraryFolder]  # folders of `sources`, by id
    progress: ItemProgress | None
    series: Item | None  # season and episode
    season: Item | None  # episode
    next_episode: EpisodeRow | None  # episode only


class FolderCounts(BaseModel):
    """Item and source counts of one folder (admin folders screen)."""

    model_config = ConfigDict(frozen=True)

    items: int
    sources: int
    missing: int
    offline: int


# -- helpers ------------------------------------------------------------------

_LEADING_ARTICLE = re.compile(r"^(the|a|an)\s+", re.IGNORECASE)


def sort_title_for(title: str) -> str:
    """Sort key of a title: lowercased, leading English article dropped ("The Thing" -> "thing")."""
    folded = title.strip().casefold()
    stripped = _LEADING_ARTICLE.sub("", folded)
    return stripped or folded


# Codecs every client the SPA runs on plays without transcoding.
_FRIENDLY_VIDEO = frozenset({"h264", "hevc"})
_FRIENDLY_AUDIO = frozenset({"aac", "mp3", "ac3"})


def _resolution_class(source: Source) -> int:
    """Lines of the 16:9 frame the source fills: 1920x800 scope counts as 1080, like 1920x1080."""
    width = source.width or 0
    height = source.height or 0
    return max(height, round(width * 9 / 16))


def _direct_play_friendly(source: Source) -> bool:
    """h264/hevc video whose first (default) audio track, if any, is aac/mp3/ac3."""
    if (source.video_codec or "").lower() not in _FRIENDLY_VIDEO:
        return False
    return not source.audio_codecs or source.audio_codecs[0].lower() in _FRIENDLY_AUDIO


def rank_sources(sources: Iterable[Source]) -> list[Source]:
    """Connected sources, best first: resolution, then direct-play-friendly codec, then bitrate.

    Ties fall back to the lowest id so the default never flips between reads.
    Sources that are not connected are left out.
    """
    connected = [s for s in sources if s.state is SourceState.CONNECTED]
    return sorted(
        connected,
        key=lambda s: (-_resolution_class(s), not _direct_play_friendly(s), -(s.bitrate or 0), s.id),
    )


def best_source(sources: Iterable[Source]) -> Source | None:
    """The default source to play, or None when nothing is connected."""
    ranked = rank_sources(sources)
    return ranked[0] if ranked else None
