"""TMDB API v3 client for movies.

Accepts either kind of TMDB credential: a v3 API key (sent as the `api_key`
query parameter) or a v4 read access token (a JWT, starts with `eyJ`, sent as
`Authorization: Bearer`). Requests go through the shared throttle under host
key `tmdb`. Text is requested in English (`language=en-US`); images in
English or without text (`include_image_language=en,null`).

Errors: a rejected credential raises `ProviderAuthError`, an unknown id answers
None, anything else (network, 5xx after the retry ladder, bad JSON) raises
`ProviderError`.
"""

from __future__ import annotations

from types import TracebackType
from typing import Any, Literal, Self

import httpx2 as httpx
from pydantic import BaseModel, ConfigDict, Field

from maneki import throttled_http
from maneki.throttled_http import get_client, throttled_get, user_agent
from maneki.video.library.providers._parse import as_dict, as_float, as_int, as_list, text, year_of
from maneki.video.library.providers.models import (
    CreditRole,
    MatchCandidate,
    ProviderAuthError,
    ProviderCredit,
    ProviderError,
    ProviderImage,
    ProviderMovie,
)

API_BASE = "https://api.themoviedb.org/3"
API_HOST = "api.themoviedb.org"
IMAGE_HOST = "image.tmdb.org"
HOST_KEY = "tmdb"
# TMDB allows roughly 40-50 requests per second per IP; stay well below it.
MIN_INTERVAL = 0.1
LANGUAGE = "en-US"
IMAGE_LANGUAGES = "en,null"
CAST_LIMIT = 20
# Smallest provider rendition wide enough for each use; the artwork cache
# scales down from it (grid 342 px, detail 1280 px).
POSTER_WIDTH = 780
BACKDROP_WIDTH = 1280
PROFILE_WIDTH = 185
PREVIEW_WIDTH = 342

ImageType = Literal["poster", "backdrop", "profile", "still"]


class TmdbImageConfig(BaseModel):
    """Image base URL and the renditions TMDB offers per image type (from `/configuration`)."""

    model_config = ConfigDict(frozen=True)

    base_url: str = "https://image.tmdb.org/t/p/"
    sizes: dict[str, list[str]] = Field(
        default_factory=lambda: {
            "poster": ["w92", "w154", "w185", "w342", "w500", "w780", "original"],
            "backdrop": ["w300", "w780", "w1280", "original"],
            "profile": ["w45", "w185", "h632", "original"],
            "still": ["w92", "w185", "w300", "original"],
        }
    )

    def url(self, file_path: str | None, image_type: ImageType, min_width: int) -> str | None:
        """Full URL of the smallest rendition of `file_path` at least `min_width` wide, else the original."""
        if not file_path:
            return None
        return f"{self.base_url.rstrip('/')}/{self._size(image_type, min_width)}/{file_path.lstrip('/')}"

    def _size(self, image_type: ImageType, min_width: int) -> str:
        widths = sorted(
            (int(size[1:]), size) for size in self.sizes.get(image_type, []) if size[:1] == "w" and size[1:].isdigit()
        )
        for width, size in widths:
            if width >= min_width:
                return size
        return "original"


def is_online(timeout: float = 0.5) -> bool:
    """True when the TMDB API host answers a TCP connect."""
    return throttled_http.is_online(host=API_HOST, timeout=timeout)


class TmdbClient:
    """TMDB movie search and details. Close it when done (or use it as a context manager)."""

    def __init__(self, api_key: str, *, client: httpx.Client | None = None) -> None:
        key = api_key.strip()
        if not key:
            raise ValueError("TMDB needs an API key or a read access token")
        self._key = key
        self._bearer = key.startswith("eyJ")
        self._client = client or get_client(user_agent("video"))
        self._owns_client = client is None
        self._image_config: TmdbImageConfig | None = None

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.close()

    def search_movie(self, title: str, year: int | None = None) -> list[MatchCandidate]:
        """Movies matching `title` (and `year` when given), in TMDB's relevance order."""
        params = {"query": title, "include_adult": "false", "language": LANGUAGE}
        if year is not None:
            params["year"] = str(year)
        data = self._get("/search/movie", params)
        if data is None:
            return []
        config = self.image_config()
        return [c for c in (_candidate(r, config) for r in as_list(data.get("results"))) if c is not None]

    def movie(self, tmdb_id: int) -> ProviderMovie | None:
        """Details, credits, images, external ids and alternative titles of one movie in one request.

        None when TMDB has no such id.
        """
        data = self._get(
            f"/movie/{tmdb_id}",
            {
                "append_to_response": "credits,images,external_ids,alternative_titles",
                "language": LANGUAGE,
                "include_image_language": IMAGE_LANGUAGES,
            },
        )
        if data is None:
            return None
        return _movie(data, self.image_config())

    def find_by_imdb(self, imdb_id: str) -> MatchCandidate | None:
        """The TMDB movie for an IMDb id (`tt0133093`), else None."""
        data = self._get(f"/find/{imdb_id}", {"external_source": "imdb_id", "language": LANGUAGE})
        if data is None:
            return None
        config = self.image_config()
        for result in as_list(data.get("movie_results")):
            if (candidate := _candidate(result, config)) is not None:
                return candidate
        return None

    def image_config(self) -> TmdbImageConfig:
        """Image base URL and sizes from `/configuration`, fetched once per client."""
        if self._image_config is None:
            images = as_dict((self._get("/configuration", {}) or {}).get("images"))
            default = TmdbImageConfig()
            sizes = dict(default.sizes)
            for image_type in ("poster", "backdrop", "profile", "still"):
                listed = [s for s in images.get(f"{image_type}_sizes") or [] if isinstance(s, str)]
                if listed:
                    sizes[image_type] = listed
            self._image_config = TmdbImageConfig(
                base_url=text(images.get("secure_base_url")) or default.base_url, sizes=sizes
            )
        return self._image_config

    def _get(self, path: str, params: dict[str, str]) -> dict[str, Any] | None:
        headers: dict[str, str] = {}
        query = dict(params)
        if self._bearer:
            headers["Authorization"] = f"Bearer {self._key}"
        else:
            query["api_key"] = self._key
        try:
            response = throttled_get(
                self._client,
                f"{API_BASE}{path}",
                host_key=HOST_KEY,
                min_interval=MIN_INTERVAL,
                params=query,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            # The exception text can carry the request URL, which holds a v3 key.
            raise ProviderError(f"tmdb: request failed ({type(exc).__name__})") from None
        if response.status_code == 401:
            raise ProviderAuthError("tmdb: the API key or read access token was rejected")
        if response.status_code == 404:
            return None
        if not response.is_success:
            raise ProviderError(f"tmdb: HTTP {response.status_code} for {path}")
        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderError(f"tmdb: unreadable answer for {path}") from exc
        if not isinstance(data, dict):
            raise ProviderError(f"tmdb: unexpected answer for {path}")
        return data


def _candidate(result: dict[str, Any], config: TmdbImageConfig) -> MatchCandidate | None:
    tmdb_id = as_int(result.get("id"))
    title = text(result.get("title"))
    if tmdb_id is None or title is None:
        return None
    return MatchCandidate(
        provider="tmdb",
        provider_id=tmdb_id,
        title=title,
        year=year_of(result.get("release_date")),
        overview=text(result.get("overview")),
        poster_url=config.url(text(result.get("poster_path")), "poster", PREVIEW_WIDTH),
    )


def _movie(data: dict[str, Any], config: TmdbImageConfig) -> ProviderMovie | None:
    tmdb_id = as_int(data.get("id"))
    title = text(data.get("title"))
    if tmdb_id is None or title is None:
        return None
    runtime_min = as_int(data.get("runtime"))
    original_title = text(data.get("original_title"))
    return ProviderMovie(
        tmdb_id=tmdb_id,
        imdb_id=text(data.get("imdb_id")) or text(as_dict(data.get("external_ids")).get("imdb_id")),
        title=title,
        original_title=original_title if original_title != title else None,
        alternative_titles=[
            alt
            for entry in as_list(as_dict(data.get("alternative_titles")).get("titles"))
            if (alt := text(entry.get("title")))
        ],
        year=year_of(data.get("release_date")),
        release_date=text(data.get("release_date")),
        overview=text(data.get("overview")),
        genres=[name for g in as_list(data.get("genres")) if (name := text(g.get("name")))],
        rating=as_float(data.get("vote_average")) or None,
        runtime_s=runtime_min * 60 if runtime_min else None,
        poster_url=config.url(text(data.get("poster_path")), "poster", POSTER_WIDTH),
        backdrop_url=config.url(text(data.get("backdrop_path")), "backdrop", BACKDROP_WIDTH),
        images=_images(as_dict(data.get("images")), config),
        credits=_credits(as_dict(data.get("credits")), config),
    )


def _images(images: dict[str, Any], config: TmdbImageConfig) -> list[ProviderImage]:
    out: list[ProviderImage] = []
    specs: tuple[tuple[str, Literal["poster", "backdrop"], int], ...] = (
        ("posters", "poster", POSTER_WIDTH),
        ("backdrops", "backdrop", BACKDROP_WIDTH),
    )
    for field, kind, width in specs:
        for image in as_list(images.get(field)):
            url = config.url(text(image.get("file_path")), kind, width)
            if url is None:
                continue
            out.append(
                ProviderImage(
                    kind=kind,
                    url=url,
                    width=as_int(image.get("width")),
                    height=as_int(image.get("height")),
                    language=text(image.get("iso_639_1")),
                )
            )
    return out


def _credits(credits: dict[str, Any], config: TmdbImageConfig) -> list[ProviderCredit]:
    out: list[ProviderCredit] = []
    cast = sorted(as_list(credits.get("cast")), key=lambda c: as_int(c.get("order")) or 0)
    for entry in cast[:CAST_LIMIT]:
        if person := text(entry.get("name")):
            out.append(
                ProviderCredit(
                    person=person,
                    role="cast",
                    character=text(entry.get("character")),
                    order=as_int(entry.get("order")) or 0,
                    profile_url=config.url(text(entry.get("profile_path")), "profile", PROFILE_WIDTH),
                )
            )
    seen: set[tuple[str, CreditRole]] = set()
    for index, entry in enumerate(as_list(credits.get("crew"))):
        person = text(entry.get("name"))
        role: CreditRole | None = (
            "director" if entry.get("job") == "Director" else "writer" if entry.get("department") == "Writing" else None
        )
        if person is None or role is None or (person, role) in seen:
            continue
        seen.add((person, role))
        out.append(
            ProviderCredit(
                person=person,
                role=role,
                order=index,
                profile_url=config.url(text(entry.get("profile_path")), "profile", PROFILE_WIDTH),
            )
        )
    return out
