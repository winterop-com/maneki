"""TMDB movie client against recorded responses on a mock transport."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest

from maneki.video.library.providers.models import ProviderAuthError, ProviderError
from maneki.video.library.providers.tmdb import TmdbClient

FIXTURES = Path(__file__).parent / "fixtures" / "video_library" / "providers"
V4_TOKEN = "eyJhbGciOiJIUzI1NiJ9.read-token.sig"

Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture(autouse=True)
def _fast_http(monkeypatch: pytest.MonkeyPatch) -> None:
    from maneki import throttled_http
    from maneki.video.library.providers import tmdb

    monkeypatch.setattr(tmdb, "MIN_INTERVAL", 0.0)
    monkeypatch.setattr(throttled_http, "RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    monkeypatch.setattr(throttled_http, "_throttles", {})
    monkeypatch.setattr(throttled_http, "_exhausted_ladders", {})


def _fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


def _routes(requests: list[httpx.Request]) -> Handler:
    """Serve the recorded TMDB answers by path; log every request."""
    by_path = {
        "/3/configuration": "tmdb_configuration.json",
        "/3/search/movie": "tmdb_search_movie.json",
        "/3/movie/603": "tmdb_movie_603.json",
        "/3/find/tt0133093": "tmdb_find_imdb.json",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        name = by_path.get(request.url.path)
        if name is None:
            return httpx.Response(404, json=_fixture("tmdb_404.json"))
        return httpx.Response(200, json=_fixture(name))

    return handler


def _client(handler: Handler, key: str = "v3-key") -> TmdbClient:
    return TmdbClient(key, client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_movie_returns_details_credits_images_and_ids() -> None:
    requests: list[httpx.Request] = []
    movie = _client(_routes(requests)).movie(603)

    assert movie is not None
    assert (movie.tmdb_id, movie.imdb_id, movie.title, movie.year) == (603, "tt0133093", "The Matrix", 1999)
    assert movie.original_title is None
    assert movie.alternative_titles == ["Matriks", "Matrix"]
    assert movie.genres == ["Action", "Science Fiction"]
    assert movie.runtime_s == 136 * 60
    assert movie.rating == 8.2
    assert movie.poster_url == "https://image.tmdb.org/t/p/w780/f89U3ADr1oiB1s9GkdPOEpXUk5H.jpg"
    assert movie.backdrop_url == "https://image.tmdb.org/t/p/w1280/ncEsesgOJDNrTUED89hYbA117wo.jpg"
    assert [(i.kind, i.language) for i in movie.images] == [("poster", "en"), ("poster", "en"), ("backdrop", None)]

    cast = [(c.person, c.character) for c in movie.credits if c.role == "cast"]
    assert cast == [
        ("Keanu Reeves", "Thomas A. Anderson / Neo"),
        ("Laurence Fishburne", "Morpheus"),
        ("Carrie-Anne Moss", "Trinity"),
    ]
    assert movie.credits[0].profile_url == "https://image.tmdb.org/t/p/w185/4D0PpNI0kmP58hgrwGC3wCjxhnm.jpg"
    assert movie.credits[1].profile_url is None
    assert [c.person for c in movie.credits if c.role == "director"] == ["Lana Wachowski", "Lilly Wachowski"]
    # Writer and Screenplay jobs collapse into one writer credit per person; camera crew is dropped.
    assert [c.person for c in movie.credits if c.role == "writer"] == ["Lana Wachowski", "Lilly Wachowski"]

    detail = next(r for r in requests if r.url.path == "/3/movie/603")
    assert detail.url.params["append_to_response"] == "credits,images,external_ids,alternative_titles"
    assert detail.url.params["api_key"] == "v3-key"
    assert "Authorization" not in detail.headers


def test_image_configuration_is_fetched_once_per_client() -> None:
    requests: list[httpx.Request] = []
    client = _client(_routes(requests))
    client.movie(603)
    client.search_movie("The Matrix", 1999)
    assert [r.url.path for r in requests].count("/3/configuration") == 1


def test_v4_read_token_is_sent_as_bearer() -> None:
    requests: list[httpx.Request] = []
    _client(_routes(requests), key=V4_TOKEN).movie(603)
    assert all(r.headers["Authorization"] == f"Bearer {V4_TOKEN}" for r in requests)
    assert all("api_key" not in r.url.params for r in requests)


def test_search_movie_returns_candidates_with_preview_posters() -> None:
    requests: list[httpx.Request] = []
    candidates = _client(_routes(requests)).search_movie("The Matrix", 1999)

    assert [(c.provider, c.provider_id, c.title, c.year) for c in candidates] == [
        ("tmdb", 603, "The Matrix", 1999),
        ("tmdb", 1072790, "The Matrix Reloaded Revisited", None),
    ]
    assert candidates[0].poster_url == "https://image.tmdb.org/t/p/w342/f89U3ADr1oiB1s9GkdPOEpXUk5H.jpg"
    assert candidates[1].poster_url is None
    assert candidates[1].overview is None
    search = next(r for r in requests if r.url.path == "/3/search/movie")
    assert (search.url.params["query"], search.url.params["year"]) == ("The Matrix", "1999")


def test_find_by_imdb_returns_the_movie() -> None:
    candidate = _client(_routes([])).find_by_imdb("tt0133093")
    assert candidate is not None
    assert (candidate.provider_id, candidate.title) == (603, "The Matrix")


def test_find_by_imdb_without_a_movie_result_is_none() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/3/configuration":
            return httpx.Response(200, json=_fixture("tmdb_configuration.json"))
        return httpx.Response(200, json={"movie_results": [], "tv_results": [{"id": 1}]})

    assert _client(handler).find_by_imdb("tt0903747") is None


def test_unknown_movie_is_none() -> None:
    assert _client(_routes([])).movie(1) is None


def test_rejected_key_raises_auth_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json=_fixture("tmdb_401.json"))

    with pytest.raises(ProviderAuthError):
        _client(handler).movie(603)


def test_server_error_after_retries_raises_provider_error() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503)

    with pytest.raises(ProviderError) as info:
        _client(handler).search_movie("The Matrix")
    assert not isinstance(info.value, ProviderAuthError)
    assert calls == 3  # first try plus the two-step retry ladder


def test_network_error_does_not_leak_the_key() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

    with pytest.raises(ProviderError) as info:
        _client(handler, key="secret-v3-key").movie(603)
    assert "secret-v3-key" not in str(info.value)
