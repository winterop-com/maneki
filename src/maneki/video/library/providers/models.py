"""Provider-neutral records the TMDB and TVDB clients return.

Field names follow the library contract (`ItemDetail`, `Credit`,
`MatchCandidate`). Image fields hold the provider's full image URLs; the
artwork cache turns them into local artwork keys.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

ProviderName = Literal["tmdb", "tvdb"]
CreditRole = Literal["cast", "director", "writer"]
ImageKind = Literal["poster", "backdrop", "still"]


class ProviderError(Exception):
    """A provider request failed (network, server error or an unreadable answer); try again later."""


class ProviderAuthError(ProviderError):
    """The provider rejected the configured API key (or TVDB PIN)."""


class ProviderImage(BaseModel):
    """One piece of provider artwork."""

    model_config = ConfigDict(frozen=True)

    kind: ImageKind
    url: str
    width: int | None = None
    height: int | None = None
    language: str | None = None


class ProviderCredit(BaseModel):
    """A person on a movie or series: cast with their character, or a director or writer."""

    model_config = ConfigDict(frozen=True)

    person: str
    role: CreditRole
    character: str | None = None
    order: int = 0
    profile_url: str | None = None


class ProviderMovie(BaseModel):
    """A TMDB movie with details, credits, images, external ids and alternative titles."""

    model_config = ConfigDict(frozen=True)

    tmdb_id: int
    imdb_id: str | None = None
    title: str
    original_title: str | None = None
    alternative_titles: list[str] = Field(default_factory=list)  # regional and working titles, for matching
    year: int | None = None
    release_date: str | None = None
    overview: str | None = None
    genres: list[str] = Field(default_factory=list)
    rating: float | None = None
    runtime_s: int | None = None
    poster_url: str | None = None
    backdrop_url: str | None = None
    images: list[ProviderImage] = Field(default_factory=list)
    credits: list[ProviderCredit] = Field(default_factory=list)


class ProviderSeason(BaseModel):
    """A season of a TVDB series in aired order (season 0 holds the specials)."""

    model_config = ConfigDict(frozen=True)

    tvdb_id: int
    season_no: int
    title: str | None = None
    poster_url: str | None = None


class ProviderSeries(BaseModel):
    """A TVDB series with overview, genres, artwork, cast and its aired-order seasons."""

    model_config = ConfigDict(frozen=True)

    tvdb_id: int
    tmdb_id: int | None = None
    imdb_id: str | None = None
    title: str
    original_title: str | None = None
    original_language: str | None = None
    year: int | None = None
    first_aired: str | None = None
    overview: str | None = None
    genres: list[str] = Field(default_factory=list)
    rating: float | None = None
    runtime_s: int | None = None
    poster_url: str | None = None
    backdrop_url: str | None = None
    images: list[ProviderImage] = Field(default_factory=list)
    credits: list[ProviderCredit] = Field(default_factory=list)
    seasons: list[ProviderSeason] = Field(default_factory=list)


class ProviderEpisode(BaseModel):
    """One episode of a TVDB series in aired order."""

    model_config = ConfigDict(frozen=True)

    tvdb_id: int
    season_no: int
    episode_no: int
    title: str | None = None
    overview: str | None = None
    air_date: str | None = None
    runtime_s: int | None = None
    still_url: str | None = None


class MatchCandidate(BaseModel):
    """One search hit, enough to show in a pick list and to fetch the full record."""

    model_config = ConfigDict(frozen=True)

    provider: ProviderName
    provider_id: int
    title: str
    year: int | None = None
    overview: str | None = None
    poster_url: str | None = None
