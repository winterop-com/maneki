"""TVDB API v4 client for series, seasons and episodes.

`POST /login` with the API key (and the subscriber PIN for user-supported
keys) returns a bearer token, cached per (key, PIN) for the life of the
process. A 401 on a later request refreshes the token once; a second 401 (or a
rejected login) raises `ProviderAuthError`. Requests go through the shared
throttle under host key `tvdb`.

Language: series and episode text comes back in the series' original
language. When that is not English, the client takes the English
translation where TVDB has one (series name and overview from
`meta=translations`, episode names and overviews from the `eng` episode
listing) and keeps the original-language text where it has none. The
original name is kept as `original_title`. Artwork prefers English, then
text-free, then any language.
"""

from __future__ import annotations

import threading
from types import TracebackType
from typing import Any, Self

import httpx2 as httpx

from maneki import throttled_http
from maneki.throttled_http import get_client, throttled_request, user_agent
from maneki.video.library.providers._parse import as_dict, as_int, as_list, text, year_of
from maneki.video.library.providers.models import (
    CreditRole,
    ImageKind,
    MatchCandidate,
    ProviderAuthError,
    ProviderCredit,
    ProviderEpisode,
    ProviderError,
    ProviderImage,
    ProviderSeason,
    ProviderSeries,
)

API_BASE = "https://api4.thetvdb.com/v4"
API_HOST = "api4.thetvdb.com"
ARTWORK_BASE = "https://artworks.thetvdb.com"
HOST_KEY = "tvdb"
# TVDB publishes no hard limit; stay at a polite 10 requests per second.
MIN_INTERVAL = 0.1
ENGLISH = "eng"
CAST_LIMIT = 20
# Aired order is TVDB's `default` season type, `official` in season records.
AIRED_SEASON_TYPE = "official"
# Artwork type ids (`/artwork/types`): series poster and series background.
ARTWORK_POSTER = 2
ARTWORK_BACKGROUND = 3
_ARTWORK_KINDS: dict[int, ImageKind] = {ARTWORK_POSTER: "poster", ARTWORK_BACKGROUND: "backdrop"}
_PEOPLE_ROLES: dict[str, CreditRole] = {"Actor": "cast", "Director": "director", "Writer": "writer"}
# Hard stop for episode paging (TVDB pages hold 500 episodes).
MAX_EPISODE_PAGES = 50

_tokens: dict[tuple[str, str | None], str] = {}
_token_lock = threading.Lock()


def is_online(timeout: float = 0.5) -> bool:
    """True when the TVDB API host answers a TCP connect."""
    return throttled_http.is_online(host=API_HOST, timeout=timeout)


class TvdbClient:
    """TVDB series search, series details and episodes. Close it when done (or use it as a context manager)."""

    def __init__(self, api_key: str, pin: str | None = None, *, client: httpx.Client | None = None) -> None:
        key = api_key.strip()
        if not key:
            raise ValueError("TVDB needs an API key")
        self._key = key
        self._pin = (pin or "").strip() or None
        self._client = client or get_client(user_agent("video"))
        self._owns_client = client is None

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.close()

    def search_series(self, title: str, year: int | None = None) -> list[MatchCandidate]:
        """Series matching `title` (and `year` when given), in TVDB's relevance order."""
        params = {"query": title, "type": "series"}
        if year is not None:
            params["year"] = str(year)
        data = self._get("/search", params)
        if data is None:
            return []
        out: list[MatchCandidate] = []
        for result in as_list(data.get("data")):
            tvdb_id = as_int(result.get("tvdb_id"))
            name = text(as_dict(result.get("translations")).get(ENGLISH)) or text(result.get("name"))
            if tvdb_id is None or name is None:
                continue
            out.append(
                MatchCandidate(
                    provider="tvdb",
                    provider_id=tvdb_id,
                    title=name,
                    year=year_of(result.get("year")) or year_of(result.get("first_air_time")),
                    overview=text(as_dict(result.get("overviews")).get(ENGLISH)) or text(result.get("overview")),
                    poster_url=_artwork_url(result.get("image_url")),
                )
            )
        return out

    def series(self, tvdb_id: int) -> ProviderSeries | None:
        """Extended series record (overview, genres, artwork, cast, seasons); None when TVDB has no such id."""
        data = self._get(f"/series/{tvdb_id}/extended", {"meta": "translations", "short": "false"})
        if data is None:
            return None
        return _series(as_dict(data.get("data")))

    def episodes(self, tvdb_id: int) -> list[ProviderEpisode]:
        """Every episode in aired order, specials as season 0; empty when TVDB has no such series."""
        records, original_language = self._episode_pages(f"/series/{tvdb_id}/episodes/default")
        if original_language not in (None, ENGLISH) and records:
            english, _ = self._episode_pages(f"/series/{tvdb_id}/episodes/default/{ENGLISH}")
            by_id = {as_int(e.get("id")): e for e in english}
            records = [_overlay_english(r, by_id.get(as_int(r.get("id")))) for r in records]
        episodes = [e for e in (_episode(r) for r in records) if e is not None]
        return sorted(episodes, key=lambda e: (e.season_no, e.episode_no))

    def _episode_pages(self, path: str) -> tuple[list[dict[str, Any]], str | None]:
        records: list[dict[str, Any]] = []
        original_language: str | None = None
        for page in range(MAX_EPISODE_PAGES):
            data = self._get(path, {"page": str(page)})
            if data is None:
                break
            body = as_dict(data.get("data"))
            original_language = original_language or text(as_dict(body.get("series")).get("originalLanguage"))
            batch = as_list(body.get("episodes"))
            records.extend(batch)
            if not batch or not as_dict(data.get("links")).get("next"):
                break
        return records, original_language

    def _get(self, path: str, params: dict[str, str]) -> dict[str, Any] | None:
        token = self._token(stale=None)
        response = self._request("GET", path, params=params, headers={"Authorization": f"Bearer {token}"})
        if response.status_code == 401:
            token = self._token(stale=token)
            response = self._request("GET", path, params=params, headers={"Authorization": f"Bearer {token}"})
            if response.status_code == 401:
                raise ProviderAuthError("tvdb: the API key or PIN was rejected")
        if response.status_code == 404:
            return None
        return _json(response, path)

    def _token(self, *, stale: str | None) -> str:
        """The cached bearer token, logging in when there is none or the cached one is `stale`."""
        cache_key = (self._key, self._pin)
        with _token_lock:
            cached = _tokens.get(cache_key)
            if cached is not None and cached != stale:
                return cached
            _tokens.pop(cache_key, None)
            body = {"apikey": self._key} | ({"pin": self._pin} if self._pin else {})
            response = self._request("POST", "/login", json=body)
            if response.status_code == 401:
                raise ProviderAuthError("tvdb: the API key or PIN was rejected")
            token = text(as_dict(_json(response, "/login").get("data")).get("token"))
            if token is None:
                raise ProviderError("tvdb: login answered without a token")
            _tokens[cache_key] = token
            return token

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            return throttled_request(
                self._client, method, f"{API_BASE}{path}", host_key=HOST_KEY, min_interval=MIN_INTERVAL, **kwargs
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"tvdb: request failed ({type(exc).__name__})") from None


def _json(response: httpx.Response, path: str) -> dict[str, Any]:
    if not response.is_success:
        raise ProviderError(f"tvdb: HTTP {response.status_code} for {path}")
    try:
        data = response.json()
    except ValueError as exc:
        raise ProviderError(f"tvdb: unreadable answer for {path}") from exc
    if not isinstance(data, dict):
        raise ProviderError(f"tvdb: unexpected answer for {path}")
    return data


def _artwork_url(value: object) -> str | None:
    """Full artwork URL; older records carry a path under the artwork host."""
    url = text(value)
    if url is None:
        return None
    return f"{ARTWORK_BASE}{url}" if url.startswith("/") else url


def _translation(translations: dict[str, Any], field: str, key: str) -> str | None:
    for entry in as_list(translations.get(field)):
        if entry.get("language") == ENGLISH and (value := text(entry.get(key))):
            return value
    return None


def _series(data: dict[str, Any]) -> ProviderSeries | None:
    tvdb_id = as_int(data.get("id"))
    original_name = text(data.get("name"))
    translations = as_dict(data.get("translations"))
    title = _translation(translations, "nameTranslations", "name") or original_name
    if tvdb_id is None or title is None:
        return None
    remote_ids = {text(r.get("sourceName")): text(r.get("id")) for r in as_list(data.get("remoteIds"))}
    images = _images(as_list(data.get("artworks")))
    runtime_min = as_int(data.get("averageRuntime"))
    return ProviderSeries(
        tvdb_id=tvdb_id,
        tmdb_id=as_int(remote_ids.get("TheMovieDB.com")),
        imdb_id=remote_ids.get("IMDB"),
        title=title,
        original_title=original_name if original_name != title else None,
        original_language=text(data.get("originalLanguage")),
        year=year_of(data.get("year")) or year_of(data.get("firstAired")),
        first_aired=text(data.get("firstAired")),
        overview=_translation(translations, "overviewTranslations", "overview") or text(data.get("overview")),
        genres=[name for g in as_list(data.get("genres")) if (name := text(g.get("name")))],
        runtime_s=runtime_min * 60 if runtime_min else None,
        poster_url=_best(images, "poster") or _artwork_url(data.get("image")),
        backdrop_url=_best(images, "backdrop"),
        images=images,
        credits=_credits(as_list(data.get("characters"))),
        seasons=_seasons(as_list(data.get("seasons"))),
    )


def _images(artworks: list[dict[str, Any]]) -> list[ProviderImage]:
    """Series posters and backgrounds, best first: English, then text-free, then any; higher score first."""
    ranked: list[tuple[int, int, ProviderImage]] = []
    for artwork in artworks:
        kind = _ARTWORK_KINDS.get(as_int(artwork.get("type")) or -1)
        url = _artwork_url(artwork.get("image"))
        if kind is None or url is None:
            continue
        language = text(artwork.get("language"))
        image = ProviderImage(
            kind=kind,
            url=url,
            width=as_int(artwork.get("width")),
            height=as_int(artwork.get("height")),
            language=language,
        )
        language_rank = 0 if language == ENGLISH else 1 if language is None else 2
        ranked.append((language_rank, -(as_int(artwork.get("score")) or 0), image))
    ranked.sort(key=lambda entry: (entry[0], entry[1]))
    return [image for _, _, image in ranked]


def _best(images: list[ProviderImage], kind: ImageKind) -> str | None:
    return next((image.url for image in images if image.kind == kind), None)


def _credits(characters: list[dict[str, Any]]) -> list[ProviderCredit]:
    ordered = sorted(characters, key=lambda c: as_int(c.get("sort")) or 0)
    out: list[ProviderCredit] = []
    cast = 0
    seen: set[tuple[str, CreditRole]] = set()
    for entry in ordered:
        role = _PEOPLE_ROLES.get(text(entry.get("peopleType")) or "")
        person = text(entry.get("personName"))
        if role is None or person is None:
            continue
        if role == "cast":
            if cast >= CAST_LIMIT:
                continue
            cast += 1
        elif (person, role) in seen:
            continue
        seen.add((person, role))
        out.append(
            ProviderCredit(
                person=person,
                role=role,
                character=text(entry.get("name")) if role == "cast" else None,
                order=as_int(entry.get("sort")) or 0,
                profile_url=_artwork_url(entry.get("personImgURL")),
            )
        )
    return out


def _seasons(records: list[dict[str, Any]]) -> list[ProviderSeason]:
    seasons: dict[int, ProviderSeason] = {}
    for record in records:
        if as_dict(record.get("type")).get("type") != AIRED_SEASON_TYPE:
            continue
        season_id = as_int(record.get("id"))
        number = as_int(record.get("number"))
        if season_id is None or number is None or number in seasons:
            continue
        seasons[number] = ProviderSeason(
            tvdb_id=season_id,
            season_no=number,
            title=text(record.get("name")),
            poster_url=_artwork_url(record.get("image")),
        )
    return [seasons[number] for number in sorted(seasons)]


def _overlay_english(record: dict[str, Any], english: dict[str, Any] | None) -> dict[str, Any]:
    if english is None:
        return record
    merged = dict(record)
    for field in ("name", "overview"):
        if value := text(english.get(field)):
            merged[field] = value
    return merged


def _episode(record: dict[str, Any]) -> ProviderEpisode | None:
    tvdb_id = as_int(record.get("id"))
    season_no = as_int(record.get("seasonNumber"))
    episode_no = as_int(record.get("number"))
    if tvdb_id is None or season_no is None or episode_no is None:
        return None
    runtime_min = as_int(record.get("runtime"))
    return ProviderEpisode(
        tvdb_id=tvdb_id,
        season_no=season_no,
        episode_no=episode_no,
        title=text(record.get("name")),
        overview=text(record.get("overview")),
        air_date=text(record.get("aired")),
        runtime_s=runtime_min * 60 if runtime_min else None,
        still_url=_artwork_url(record.get("image")),
    )
