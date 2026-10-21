"""Library artwork cache: download or read, resize to grid and detail JPEGs, idempotently."""

from __future__ import annotations

import io
import os
from pathlib import Path

import httpx2 as httpx
import pytest
from PIL import Image

from maneki.video.library.artwork import ArtworkError, artwork_key, artwork_path, fetch_artwork

POSTER_URL = "https://image.tmdb.org/t/p/w780/f89U3ADr1oiB1s9GkdPOEpXUk5H.jpg"


@pytest.fixture(autouse=True)
def _fast_http(monkeypatch: pytest.MonkeyPatch) -> None:
    from maneki import throttled_http
    from maneki.video.library.providers import tmdb

    monkeypatch.setattr(tmdb, "MIN_INTERVAL", 0.0)
    monkeypatch.setattr(throttled_http, "RATE_LIMIT_SECONDS", 0.0)
    monkeypatch.setattr(throttled_http, "RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    monkeypatch.setattr(throttled_http, "_throttles", {})
    monkeypatch.setattr(throttled_http, "_exhausted_ladders", {})


def _image_bytes(width: int, height: int, fmt: str = "JPEG", mode: str = "RGB") -> bytes:
    buffer = io.BytesIO()
    Image.new(mode, (width, height), "red").save(buffer, format=fmt)
    return buffer.getvalue()


def _sizes(dest: Path, key: str) -> dict[str, tuple[int, int]]:
    out: dict[str, tuple[int, int]] = {}
    for size in ("grid", "detail"):
        with Image.open(artwork_path(dest, key, size)) as image:
            assert image.format == "JPEG"
            out[size] = image.size
    return out


def test_url_is_downloaded_once_and_resized_to_both_sizes(tmp_path: Path) -> None:
    calls: list[str] = []
    body = _image_bytes(2000, 3000)

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, content=body, headers={"Content-Type": "image/jpeg"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    key = artwork_key(POSTER_URL)
    dest = tmp_path / "artwork"

    assert fetch_artwork(POSTER_URL, key, dest, client=client) == key
    assert _sizes(dest, key) == {"grid": (342, 513), "detail": (1280, 1920)}
    first_mtimes = [artwork_path(dest, key, s).stat().st_mtime_ns for s in ("grid", "detail")]

    assert fetch_artwork(POSTER_URL, key, dest, client=client) == key
    assert calls == [POSTER_URL]
    assert [artwork_path(dest, key, s).stat().st_mtime_ns for s in ("grid", "detail")] == first_mtimes
    assert sorted(p.name for p in dest.iterdir()) == [f"{key}-detail.jpg", f"{key}-grid.jpg"]


def test_local_sidecar_is_resized_without_upscaling(tmp_path: Path) -> None:
    sidecar = tmp_path / "media" / "poster.png"
    sidecar.parent.mkdir()
    sidecar.write_bytes(_image_bytes(600, 900, fmt="PNG", mode="RGBA"))
    key = artwork_key(sidecar)
    dest = tmp_path / "artwork"

    fetch_artwork(sidecar, key, dest)
    assert _sizes(dest, key) == {"grid": (342, 513), "detail": (600, 900)}

    sidecar.unlink()  # present renditions are not re-read
    assert fetch_artwork(sidecar, key, dest) == key


def test_missing_rendition_is_rebuilt(tmp_path: Path) -> None:
    sidecar = tmp_path / "fanart.jpg"
    sidecar.write_bytes(_image_bytes(1920, 1080))
    key = artwork_key(sidecar)
    fetch_artwork(sidecar, key, tmp_path / "art")
    artwork_path(tmp_path / "art", key, "grid").unlink()

    fetch_artwork(sidecar, key, tmp_path / "art")
    assert _sizes(tmp_path / "art", key) == {"grid": (342, 192), "detail": (1280, 720)}


def test_key_follows_url_and_local_mtime(tmp_path: Path) -> None:
    sidecar = tmp_path / "poster.jpg"
    sidecar.write_bytes(_image_bytes(10, 10))
    before = artwork_key(sidecar)

    assert artwork_key(tmp_path / "." / "poster.jpg") == before
    os.utime(sidecar, ns=(1, 1))
    assert artwork_key(sidecar) != before
    assert artwork_key(POSTER_URL) == artwork_key(POSTER_URL)
    assert artwork_key(POSTER_URL) != artwork_key(POSTER_URL.replace("w780", "w342"))


def test_failed_download_raises_and_writes_nothing(tmp_path: Path) -> None:
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(404)))
    with pytest.raises(ArtworkError):
        fetch_artwork(POSTER_URL, "k", tmp_path, client=client)
    assert list(tmp_path.iterdir()) == []


def test_undecodable_image_raises(tmp_path: Path) -> None:
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b"<html>")))
    with pytest.raises(ArtworkError):
        fetch_artwork(POSTER_URL, "k", tmp_path / "art", client=client)
    assert not (tmp_path / "art").exists()
