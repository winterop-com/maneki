"""TVDB v4 series client against recorded responses on a mock transport."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest

from maneki.video.library.providers.models import ProviderAuthError
from maneki.video.library.providers.tvdb import TvdbClient

FIXTURES = Path(__file__).parent / "fixtures" / "video_library" / "providers"

Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture(autouse=True)
def _fast_http(monkeypatch: pytest.MonkeyPatch) -> None:
    from maneki import throttled_http
    from maneki.video.library.providers import tvdb

    monkeypatch.setattr(tvdb, "MIN_INTERVAL", 0.0)
    monkeypatch.setattr(tvdb, "_tokens", {})
    monkeypatch.setattr(throttled_http, "RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    monkeypatch.setattr(throttled_http, "_throttles", {})
    monkeypatch.setattr(throttled_http, "_exhausted_ladders", {})


def _fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


class FakeTvdb:
    """Recorded TVDB answers by path; tokens it issues are `token-<n>`, and only `valid` ones are accepted."""

    ROUTES = {
        "/v4/search": "tvdb_search_series.json",
        "/v4/series/81189/extended": "tvdb_series_81189_extended.json",
        "/v4/series/334824/extended": "tvdb_series_334824_extended.json",
        "/v4/series/334824/episodes/default": "tvdb_episodes_334824.json",
        "/v4/series/334824/episodes/default/eng": "tvdb_episodes_334824_eng.json",
    }

    def __init__(self, *, accept_login: bool = True) -> None:
        self.accept_login = accept_login
        self.logins: list[dict[str, Any]] = []
        self.requests: list[httpx.Request] = []
        self.valid: set[str] = set()
        self.reject_tokens = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/v4/login":
            self.logins.append(json.loads(request.content))
            if not self.accept_login:
                return httpx.Response(401, json=_fixture("tvdb_401.json"))
            token = f"token-{len(self.logins)}"
            self.valid = {token}
            return httpx.Response(200, json={"status": "success", "data": {"token": token}})
        if self.reject_tokens or request.headers.get("Authorization", "").removeprefix("Bearer ") not in self.valid:
            return httpx.Response(401, json=_fixture("tvdb_401.json"))
        if path == "/v4/series/81189/episodes/default":
            return httpx.Response(200, json=_fixture(f"tvdb_episodes_81189_page{request.url.params['page']}.json"))
        name = self.ROUTES.get(path)
        if name is None:
            return httpx.Response(404, json={"status": "failure", "message": "NotFoundException", "data": None})
        return httpx.Response(200, json=_fixture(name))

    def client(self, pin: str | None = None) -> TvdbClient:
        return TvdbClient("tvdb-key", pin, client=httpx.Client(transport=httpx.MockTransport(self.handler)))


def test_series_returns_extended_record() -> None:
    fake = FakeTvdb()
    series = fake.client(pin="1234").series(81189)

    assert series is not None
    assert (series.tvdb_id, series.tmdb_id, series.imdb_id) == (81189, 1396, "tt0903747")
    assert (series.title, series.original_title, series.year) == ("Breaking Bad", None, 2008)
    assert series.overview is not None and series.overview.startswith("Walter White")
    assert series.genres == ["Drama", "Crime"]
    assert series.runtime_s == 47 * 60
    # English poster with the higher score wins over a higher-scored Spanish one; banners are ignored.
    assert series.poster_url == "https://artworks.thetvdb.com/banners/posters/81189-2.jpg"
    assert series.backdrop_url == "https://artworks.thetvdb.com/banners/fanart/original/81189-21.jpg"
    assert [i.language for i in series.images if i.kind == "poster"] == ["eng", "eng", "spa"]
    assert [(s.season_no, s.tvdb_id) for s in series.seasons] == [(0, 137151), (1, 30272), (2, 30273)]
    assert series.seasons[1].poster_url == "https://artworks.thetvdb.com/banners/seasons/81189-1-6.jpg"
    assert [(c.person, c.role, c.character) for c in series.credits] == [
        ("Bryan Cranston", "cast", "Walter White"),
        ("Vince Gilligan", "director", None),
        ("Vince Gilligan", "writer", None),
        ("Aaron Paul", "cast", "Jesse Pinkman"),
    ]
    assert fake.logins == [{"apikey": "tvdb-key", "pin": "1234"}]
    extended = fake.requests[-1]
    assert extended.url.params["meta"] == "translations"


def test_non_english_series_takes_the_english_translation() -> None:
    series = FakeTvdb().client().series(334824)

    assert series is not None
    assert series.original_language == "deu"
    assert series.overview is not None and series.overview.startswith("A missing child")
    assert series.title == "Dark"
    assert series.original_title is None


def test_episodes_page_through_aired_order() -> None:
    fake = FakeTvdb()
    episodes = fake.client().episodes(81189)

    assert [(e.season_no, e.episode_no, e.title) for e in episodes] == [
        (0, 1, "Good Cop Bad Cop"),
        (1, 1, "Pilot"),
        (1, 2, "Cat's in the Bag..."),
        (2, 1, "Seven Thirty-Seven"),
    ]
    pilot = episodes[1]
    assert (pilot.tvdb_id, pilot.air_date, pilot.runtime_s) == (349232, "2008-01-20", 58 * 60)
    assert pilot.still_url == "https://artworks.thetvdb.com/banners/episodes/81189/349232.jpg"
    assert episodes[3].still_url == "https://artworks.thetvdb.com/banners/episodes/81189/438906.jpg"
    assert episodes[0].still_url is None
    pages = [r.url.params["page"] for r in fake.requests if r.url.path.endswith("/episodes/default")]
    assert pages == ["0", "1"]
    # English series: no second pass for translations.
    assert not any(r.url.path.endswith("/eng") for r in fake.requests)


def test_non_english_episodes_overlay_english_names_where_present() -> None:
    episodes = FakeTvdb().client().episodes(334824)

    assert [(e.episode_no, e.title, e.overview) for e in episodes] == [
        (1, "Secrets", "A boy goes missing."),
        (2, "Lügen", "Jonas kehrt zurück."),
    ]


def test_search_series_prefers_english_text() -> None:
    fake = FakeTvdb()
    candidates = fake.client().search_series("Dark", 2017)

    assert [(c.provider, c.provider_id, c.title, c.year) for c in candidates] == [
        ("tvdb", 81189, "Breaking Bad", 2008),
        ("tvdb", 334824, "Dark", 2017),
    ]
    assert candidates[1].overview is not None and candidates[1].overview.startswith("A missing child")
    assert candidates[1].poster_url == "https://artworks.thetvdb.com/banners/v4/series/334824/posters/5e6ac1d3b8b0f.jpg"
    search = fake.requests[-1]
    assert dict(search.url.params) == {"query": "Dark", "type": "series", "year": "2017"}


def test_token_is_cached_across_clients() -> None:
    fake = FakeTvdb()
    fake.client().series(81189)
    fake.client().search_series("Breaking Bad")
    assert len(fake.logins) == 1


def test_expired_token_is_refreshed_once() -> None:
    fake = FakeTvdb()
    client = fake.client()
    client.series(81189)
    fake.valid = set()  # the server forgets the token
    series = client.series(81189)

    assert series is not None
    assert len(fake.logins) == 2
    assert fake.requests[-1].headers["Authorization"] == "Bearer token-2"


def test_401_after_refresh_raises_auth_error() -> None:
    fake = FakeTvdb()
    client = fake.client()
    client.series(81189)
    fake.reject_tokens = True  # login still works, every token is refused
    with pytest.raises(ProviderAuthError):
        client.series(81189)
    assert len(fake.logins) == 2


def test_rejected_login_raises_auth_error() -> None:
    fake = FakeTvdb(accept_login=False)
    with pytest.raises(ProviderAuthError):
        fake.client().search_series("Breaking Bad")


def test_unknown_series_is_none_and_has_no_episodes() -> None:
    client = FakeTvdb().client()
    assert client.series(1) is None
    assert client.episodes(1) == []
