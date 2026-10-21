"""Library artwork cache: provider or sidecar images resized to JPEG renditions.

Each image is stored once per size as `<dest_dir>/<key>-<size>.jpg`:
`grid` (342 px wide) for cards and `detail` (1280 px wide) for the detail
page. Images narrower than a size are kept at their own width (never
upscaled). Writes are atomic (temp file + rename) and a key whose files
already exist is not fetched again.

`source` is either a provider URL (downloaded through the shared throttled
client, under the provider's host key) or a local `Path` (sidecar art next
to the media). The key comes from `artwork_key(source)`: a sha1 of the URL,
or of the absolute path plus mtime so an edited sidecar gets a new key.
"""

from __future__ import annotations

import hashlib
import io
import os
import tempfile
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import httpx2 as httpx
from PIL import Image, ImageOps

from maneki.throttled_http import get_client, throttled_get, user_agent
from maneki.video.library.providers import tmdb, tvdb

type ArtworkKey = str
ArtworkSize = Literal["grid", "detail"]

ARTWORK_WIDTHS: dict[ArtworkSize, int] = {"grid": 342, "detail": 1280}
JPEG_QUALITY = 85
# Image hosts that belong to a provider share that provider's throttle.
_PROVIDER_HOSTS: dict[str, tuple[str, float]] = {
    tmdb.IMAGE_HOST: (tmdb.HOST_KEY, tmdb.MIN_INTERVAL),
    urlsplit(tvdb.ARTWORK_BASE).hostname or "": (tvdb.HOST_KEY, tvdb.MIN_INTERVAL),
}


class ArtworkError(Exception):
    """The image could not be fetched, read or written."""


def artwork_key(source: str | Path) -> ArtworkKey:
    """Stable cache key: sha1 of a URL, or of a local file's absolute path and mtime."""
    if isinstance(source, Path):
        path = source.resolve()
        try:
            mtime_ns = path.stat().st_mtime_ns
        except OSError as exc:
            raise ArtworkError(f"artwork: cannot read {path.name}: {exc.strerror}") from exc
        material = f"{path}:{mtime_ns}"
    else:
        material = source
    return hashlib.sha1(material.encode("utf-8")).hexdigest()


def artwork_path(dest_dir: Path, key: ArtworkKey, size: ArtworkSize) -> Path:
    """Where the `size` rendition of `key` lives."""
    return dest_dir / f"{key}-{size}.jpg"


def fetch_artwork(
    source: str | Path, key: ArtworkKey, dest_dir: Path, *, client: httpx.Client | None = None
) -> ArtworkKey:
    """Make sure both renditions of `source` exist under `dest_dir` as `key`; return `key`.

    Raises `ArtworkError` when the source cannot be downloaded, read or
    decoded, or the renditions cannot be written.
    """
    missing: list[ArtworkSize] = [size for size in ARTWORK_WIDTHS if not artwork_path(dest_dir, key, size).is_file()]
    if not missing:
        return key
    data = _read_local(source) if isinstance(source, Path) else _download(source, client)
    try:
        with Image.open(io.BytesIO(data)) as opened:
            image = ImageOps.exif_transpose(opened).convert("RGB")
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise ArtworkError(f"artwork: unreadable image for {key}: {exc}") from exc
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        for size in missing:
            _write_jpeg(_scaled(image, ARTWORK_WIDTHS[size]), artwork_path(dest_dir, key, size))
    except OSError as exc:
        raise ArtworkError(f"artwork: cannot write {key}: {exc}") from exc
    return key


def _read_local(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise ArtworkError(f"artwork: cannot read {path.name}: {exc.strerror}") from exc


def _download(url: str, client: httpx.Client | None) -> bytes:
    host = urlsplit(url).hostname or ""
    host_key, min_interval = _PROVIDER_HOSTS.get(host, (host, None))
    owned = client is None
    http = client or get_client(user_agent("video"))
    try:
        response = throttled_get(http, url, host_key=host_key, min_interval=min_interval, headers={"Accept": "image/*"})
    except httpx.HTTPError as exc:
        raise ArtworkError(f"artwork: download failed for {url}: {type(exc).__name__}") from exc
    finally:
        if owned:
            http.close()
    if not response.is_success:
        raise ArtworkError(f"artwork: HTTP {response.status_code} for {url}")
    return response.content


def _scaled(image: Image.Image, width: int) -> Image.Image:
    if image.width <= width:
        return image
    height = max(1, round(image.height * width / image.width))
    return image.resize((width, height), Image.Resampling.LANCZOS)


def _write_jpeg(image: Image.Image, target: Path) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.stem}-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            image.save(handle, format="JPEG", quality=JPEG_QUALITY, optimize=True)
        os.replace(tmp_name, target)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
