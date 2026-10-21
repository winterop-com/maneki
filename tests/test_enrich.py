"""--enrich providers (MusicBrainz + Cover Art Archive) with mocked HTTP."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import httpx2 as httpx
import pytest

from maneki.audio.enrich.coverart import CoverArtArchiveProvider
from maneki.audio.enrich.musicbrainz import MusicBrainzProvider
from maneki.audio.enrich.musichoarders import build_search_url
from maneki.audio.metadata import AlbumSummary

Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture(autouse=True)
def _fast_http(monkeypatch: pytest.MonkeyPatch) -> None:
    """No real throttling or backoff in unit tests; reset the per-host state each test."""
    from maneki import throttled_http

    monkeypatch.setattr(throttled_http, "RATE_LIMIT_SECONDS", 0.0)
    monkeypatch.setattr(throttled_http, "RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    monkeypatch.setattr(throttled_http, "_throttles", {})
    monkeypatch.setattr(throttled_http, "_exhausted_ladders", {})


def _client_with(handler: Handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_musicbrainz_returns_top_release_when_score_above_threshold() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/release/")
        assert "release:" in request.url.params.get("query", "")
        return httpx.Response(
            200,
            json={
                "releases": [
                    {"id": "abc-123", "score": 100, "title": "Night Visions"},
                    {"id": "def-456", "score": 80},
                ]
            },
        )

    client = _client_with(handler)
    summary = AlbumSummary(album="Night Visions", album_artist="Imagine Dragons", year="2012")
    result = MusicBrainzProvider(client=client).enrich(summary, [])
    assert result.musicbrainz is not None
    assert result.musicbrainz.album_id == "abc-123"


def test_musicbrainz_fills_artist_and_release_group_ids_when_present() -> None:
    """The MB search response carries artist-credit + release-group inline; populate all three."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "releases": [
                    {
                        "id": "rel-mbid",
                        "score": 100,
                        "title": "Night Visions",
                        "artist-credit": [
                            {
                                "name": "Imagine Dragons",
                                "artist": {"id": "art-mbid", "name": "Imagine Dragons"},
                            }
                        ],
                        "release-group": {
                            "id": "rg-mbid",
                            "title": "Night Visions",
                            "primary-type": "Album",
                        },
                    }
                ]
            },
        )

    client = _client_with(handler)
    summary = AlbumSummary(album="Night Visions", album_artist="Imagine Dragons")
    result = MusicBrainzProvider(client=client).enrich(summary, [])
    assert result.musicbrainz is not None
    assert result.musicbrainz.album_id == "rel-mbid"
    assert result.musicbrainz.artist_id == "art-mbid"
    assert result.musicbrainz.release_group_id == "rg-mbid"
    # Per-track recording MBIDs live on SourceTrack.mb_recording_id; the
    # album-level MusicBrainzIds no longer carries a track_id field.
    assert not hasattr(result.musicbrainz, "track_id")


def test_musicbrainz_fills_per_track_recording_ids_via_followup_call() -> None:
    """After release-search succeeds, fetch recordings to fill mb_recording_id per track."""
    from pathlib import Path as _Path

    from maneki.audio.metadata import SourceTrack

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/release/"):
            # Search response — score>=90 so the lookup proceeds.
            return httpx.Response(
                200,
                json={"releases": [{"id": "rel-abc", "score": 100, "title": "Arrival"}]},
            )
        # Per-release recordings lookup.
        if "/release/rel-abc" in request.url.path:
            assert request.url.params.get("inc") == "recordings"
            return httpx.Response(
                200,
                json={
                    "id": "rel-abc",
                    "media": [
                        {
                            "position": 1,
                            "tracks": [
                                {"position": 1, "title": "Dancing Queen", "recording": {"id": "rec-001"}},
                                {"position": 2, "title": "Money", "recording": {"id": "rec-002"}},
                            ],
                        }
                    ],
                },
            )
        raise AssertionError(f"unexpected URL: {request.url}")

    tracks = [
        SourceTrack(path=_Path("/x/01.flac"), title="Dancing Queen", track_no=1, disc_no=1),
        SourceTrack(path=_Path("/x/02.flac"), title="Money", track_no=2, disc_no=1),
    ]
    summary = AlbumSummary(album="Arrival", album_artist="ABBA")
    result = MusicBrainzProvider(client=_client_with(handler)).enrich(summary, tracks)
    assert result.musicbrainz is not None
    assert result.musicbrainz.album_id == "rel-abc"
    assert tracks[0].mb_recording_id == "rec-001"
    assert tracks[1].mb_recording_id == "rec-002"


def test_musicbrainz_per_track_recording_ids_handle_multi_disc() -> None:
    """Per-track lookup maps by (disc, position) for multi-disc releases."""
    from pathlib import Path as _Path

    from maneki.audio.metadata import SourceTrack

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/release/"):
            return httpx.Response(200, json={"releases": [{"id": "rel-x", "score": 100}]})
        return httpx.Response(
            200,
            json={
                "id": "rel-x",
                "media": [
                    {"position": 1, "tracks": [{"position": 1, "recording": {"id": "rec-d1t1"}}]},
                    {"position": 2, "tracks": [{"position": 1, "recording": {"id": "rec-d2t1"}}]},
                ],
            },
        )

    tracks = [
        SourceTrack(path=_Path("/x/d1.flac"), track_no=1, disc_no=1),
        SourceTrack(path=_Path("/x/d2.flac"), track_no=1, disc_no=2),
    ]
    MusicBrainzProvider(client=_client_with(handler)).enrich(AlbumSummary(album="Multi", album_artist="X"), tracks)
    assert tracks[0].mb_recording_id == "rec-d1t1"
    assert tracks[1].mb_recording_id == "rec-d2t1"


def test_musicbrainz_per_track_lookup_failure_is_non_fatal() -> None:
    """A 500 on the per-track call doesn't block the album-level enrichment."""
    from pathlib import Path as _Path

    from maneki.audio.metadata import SourceTrack

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/release/"):
            return httpx.Response(200, json={"releases": [{"id": "rel-y", "score": 100}]})
        return httpx.Response(503, text="MB unavailable")

    tracks = [SourceTrack(path=_Path("/x/01.flac"), track_no=1, disc_no=1)]
    result = MusicBrainzProvider(client=_client_with(handler)).enrich(
        AlbumSummary(album="Album", album_artist="Artist"),
        tracks,
    )
    # Album-level IDs still populated.
    assert result.musicbrainz is not None
    assert result.musicbrainz.album_id == "rel-y"
    # Per-track recording ID left unset.
    assert tracks[0].mb_recording_id is None
    # Warning surfaced.
    assert any("per-track lookup failed" in n for n in result.notes)


def test_musicbrainz_handles_missing_artist_credit_gracefully() -> None:
    """Older MB responses sometimes lack artist-credit[].artist.id — must not crash."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "releases": [
                    {
                        "id": "rel-mbid",
                        "score": 100,
                        "title": "Album",
                        # name-only credit, no nested artist dict
                        "artist-credit": [{"name": "Some Artist"}],
                    }
                ]
            },
        )

    client = _client_with(handler)
    summary = AlbumSummary(album="Album", album_artist="Some Artist")
    result = MusicBrainzProvider(client=client).enrich(summary, [])
    assert result.musicbrainz is not None
    assert result.musicbrainz.album_id == "rel-mbid"
    assert result.musicbrainz.artist_id is None
    assert result.musicbrainz.release_group_id is None


def test_musicbrainz_skips_low_confidence_matches() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"releases": [{"id": "abc-123", "score": 70}]})

    client = _client_with(handler)
    summary = AlbumSummary(album="Some Album", album_artist="Some Artist")
    result = MusicBrainzProvider(client=client).enrich(summary, [])
    assert result.musicbrainz is None
    assert any("no release matched" in n for n in result.notes)


def test_musicbrainz_retries_without_edition_suffix() -> None:
    """`Album (Deluxe Edition)` misses on MB (edition is a disambiguation there); retry bare."""
    queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        query = request.url.params.get("query", "")
        queries.append(query)
        if "Deluxe" in query:
            return httpx.Response(200, json={"releases": []})
        return httpx.Response(200, json={"releases": [{"id": "akom-2011", "score": 100}]})

    client = _client_with(handler)
    summary = AlbumSummary(album="A Kind Of Magic (Deluxe Edition)", album_artist="Queen")
    result = MusicBrainzProvider(client=client).enrich(summary, [])
    assert result.musicbrainz is not None
    assert result.musicbrainz.album_id == "akom-2011"
    assert len(queries) == 2
    assert 'release:"A Kind Of Magic"' in queries[1]


def test_musicbrainz_does_not_retry_when_title_has_no_edition_suffix() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"releases": []})

    client = _client_with(handler)
    summary = AlbumSummary(album="The Works", album_artist="Queen")
    result = MusicBrainzProvider(client=client).enrich(summary, [])
    assert result.musicbrainz is None
    assert calls == 1


def test_throttled_get_retries_transient_503() -> None:
    """MB's overload/rate-limit 503 is retried; the eventual 200 reaches the provider."""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls < 3:
            return httpx.Response(503, text="Service Temporarily Unavailable")
        return httpx.Response(200, json={"releases": [{"id": "rel-1", "score": 100}]})

    client = _client_with(handler)
    summary = AlbumSummary(album="Toxicity", album_artist="System Of A Down")
    result = MusicBrainzProvider(client=client).enrich(summary, [])
    assert calls == 3
    assert result.musicbrainz is not None
    assert result.musicbrainz.album_id == "rel-1"


def test_throttled_get_gives_up_after_backoff_exhausted(monkeypatch: pytest.MonkeyPatch) -> None:
    from maneki import throttled_http

    monkeypatch.setattr(throttled_http, "RETRY_BACKOFF_SECONDS", (0.0,))
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503, text="Service Temporarily Unavailable")

    client = _client_with(handler)
    summary = AlbumSummary(album="Toxicity", album_artist="System Of A Down")
    result = MusicBrainzProvider(client=client).enrich(summary, [])
    assert calls == 2
    assert result.musicbrainz is None
    assert any("lookup failed" in n for n in result.notes)


def test_throttled_get_breaker_stops_retrying_after_repeated_outage(monkeypatch: pytest.MonkeyPatch) -> None:
    """After RETRY_BREAKER_THRESHOLD exhausted ladders the host is single-shot."""
    from maneki import throttled_http

    monkeypatch.setattr(throttled_http, "RETRY_BACKOFF_SECONDS", (0.0,))
    monkeypatch.setattr(throttled_http, "RETRY_BREAKER_THRESHOLD", 2)
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503, text="down")

    client = _client_with(handler)
    for _ in range(2):
        throttled_http.throttled_get(client, "https://musicbrainz.org/ws/2/release/", host_key="musicbrainz.org")
    assert calls == 4  # two ladders of (attempt + 1 retry)
    throttled_http.throttled_get(client, "https://musicbrainz.org/ws/2/release/", host_key="musicbrainz.org")
    assert calls == 5  # breaker tripped: single shot, no retry


def test_retry_after_header_is_sanitised() -> None:
    from maneki import throttled_http

    def response_with(value: str) -> httpx.Response:
        return httpx.Response(503, headers={"Retry-After": value})

    assert throttled_http._retry_delay(response_with("3"), 9.0) == 3.0
    assert throttled_http._retry_delay(response_with("nan"), 9.0) == 9.0
    assert throttled_http._retry_delay(response_with("inf"), 9.0) == 9.0
    assert throttled_http._retry_delay(response_with("-5"), 9.0) == 9.0
    assert throttled_http._retry_delay(response_with("Wed, 21 Oct 2015 07:28:00 GMT"), 9.0) == 9.0
    assert throttled_http._retry_delay(response_with("999"), 9.0) == throttled_http.MAX_RETRY_AFTER_SECONDS


def test_musicbrainz_no_edition_fallback_when_edition_title_scored_low() -> None:
    """A low-confidence hit on the edition title must not fall through to the bare title."""
    queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        queries.append(request.url.params.get("query", ""))
        return httpx.Response(200, json={"releases": [{"id": "deluxe", "score": 85}]})

    summary = AlbumSummary(album="Nevermind (Deluxe Edition)", album_artist="Nirvana")
    result = MusicBrainzProvider(client=_client_with(handler)).enrich(summary, [])
    assert result.musicbrainz is None
    assert len(queries) == 1


def test_musicbrainz_handles_va_compilations() -> None:
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["query"] = request.url.params.get("query", "")
        return httpx.Response(200, json={"releases": []})

    client = _client_with(handler)
    summary = AlbumSummary(album="Mix", album_artist="VA", is_compilation=True)
    MusicBrainzProvider(client=client).enrich(summary, [])
    assert "Various Artists" in captured["query"]


def test_coverartarchive_fetch_returns_candidate_on_hit() -> None:
    from io import BytesIO

    from PIL import Image

    # Real (tiny) JPEG so the decode-and-measure step inside fetch() succeeds.
    img = Image.new("RGB", (40, 40), color=(120, 80, 200))
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=80)
    cover_bytes = buf.getvalue()

    def handler(request: httpx.Request) -> httpx.Response:
        assert "release/abc-123/front-1200" in request.url.path
        return httpx.Response(200, content=cover_bytes, headers={"content-type": "image/jpeg"})

    client = _client_with(handler)
    result = CoverArtArchiveProvider(client=client).fetch("abc-123")
    assert len(result.extra_covers) == 1
    assert result.extra_covers[0].data == cover_bytes
    assert result.extra_covers[0].mime == "image/jpeg"
    assert result.extra_covers[0].source.value == "online"
    assert result.extra_covers[0].width == 40 and result.extra_covers[0].height == 40


def test_coverartarchive_fetch_returns_empty_on_5xx() -> None:
    """Internet Archive's CDN occasionally 500s; we must not crash."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    client = _client_with(handler)
    result = CoverArtArchiveProvider(client=client).fetch("flaky-mbid")
    assert result.extra_covers == []
    assert any("HTTP 500" in n for n in result.notes)


def test_coverartarchive_fetch_returns_empty_on_404() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    client = _client_with(handler)
    result = CoverArtArchiveProvider(client=client).fetch("missing-mbid")
    assert result.extra_covers == []
    assert any("no art" in n for n in result.notes)


def test_acoustid_parses_best_recording_match(tmp_path: Path) -> None:
    """A confident AcoustID hit fills in title + artist from the top recording."""
    from pathlib import Path as _P

    from maneki.audio.enrich import acoustid as acoustid_mod
    from maneki.audio.enrich.acoustid import AcoustIdProvider, FingerprintResult

    payload = {
        "status": "ok",
        "results": [
            {
                "score": 0.97,
                "id": "<acoustid-uuid>",
                "recordings": [
                    {
                        "id": "<recording-mbid>",
                        "title": "Sweet",
                        "artists": [{"id": "<artist-mbid>", "name": "Blockbuster"}],
                    }
                ],
            }
        ],
    }

    def http_handler(request: httpx.Request) -> httpx.Response:
        assert "v2/lookup" in request.url.path
        assert request.url.params.get("client") == "test-key"
        assert "fingerprint" in request.url.params
        return httpx.Response(200, json=payload)

    def fake_fingerprint(_path: _P) -> FingerprintResult:
        return FingerprintResult(fingerprint="AAAA", duration=180.0)

    mock_client = _client_with(http_handler)
    p = AcoustIdProvider("test-key", client=mock_client)
    # Patch the module-level fingerprint() so we don't actually shell out to fpcalc.
    original = acoustid_mod.fingerprint
    acoustid_mod.fingerprint = fake_fingerprint  # type: ignore[assignment]
    try:
        match = p.lookup(tmp_path / "track.mp3")
    finally:
        acoustid_mod.fingerprint = original

    assert match is not None
    assert match.score == 0.97
    assert match.title == "Sweet"
    assert match.artist == "Blockbuster"
    assert match.recording_id == "<recording-mbid>"


def test_acoustid_returns_none_below_confidence_threshold(tmp_path: Path) -> None:
    """A 0.5-confidence hit shouldn't poison title/artist with a weak match."""
    from pathlib import Path as _P

    from maneki.audio.enrich import acoustid as acoustid_mod
    from maneki.audio.enrich.acoustid import AcoustIdProvider, FingerprintResult

    payload = {"status": "ok", "results": [{"score": 0.5, "recordings": [{"title": "Wrong"}]}]}

    def http_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    def fake_fingerprint(_path: _P) -> FingerprintResult:
        return FingerprintResult(fingerprint="AAAA", duration=180.0)

    mock_client = _client_with(http_handler)
    p = AcoustIdProvider("test-key", client=mock_client)
    original = acoustid_mod.fingerprint
    acoustid_mod.fingerprint = fake_fingerprint  # type: ignore[assignment]
    try:
        match = p.lookup(tmp_path / "track.mp3")
    finally:
        acoustid_mod.fingerprint = original

    assert match is None


def test_musichoarders_url_pre_fills_artist_and_album() -> None:
    url = build_search_url("Imagine Dragons", "Night Visions")
    assert "artist=Imagine+Dragons" in url
    assert "album=Night+Visions" in url
    assert url.startswith("https://covers.musichoarders.xyz/")
