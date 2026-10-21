"""Kodi `.nfo` sidecars and local artwork next to media files.

Reads `movie.nfo` / `<name>.nfo`, `tvshow.nfo` and episode
(`<episodedetails>`) `.nfo` files into `NfoData`, including the provider ids
that pin a match: `<uniqueid type="tmdb|tvdb|imdb">`, the legacy `<id>`,
`<tmdbid>` / `<tvdbid>` / `<imdbid>`, a TVDB `<episodeguide>`, and
URL-only `.nfo` files (or URLs after the XML) pointing at TMDB, TVDB or IMDb.

Parsing is defensive: files are capped at `MAX_NFO_BYTES`, documents with a
DTD are refused (no entity declarations, so no entity expansion and no
external entities), and broken XML yields `None` with one warning per file.
Nothing here ever writes to a media folder.
"""

from __future__ import annotations

import json
import logging
import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from maneki.video.library.parse import is_bucket_dir, season_from_dir, series_folder

log = logging.getLogger(__name__)

MAX_NFO_BYTES = 2 * 1024 * 1024

NfoKind = Literal["movie", "tvshow", "episode"]
ArtKind = Literal["movie", "series", "episode"]

_ROOT_TAGS: dict[NfoKind, str] = {"movie": "movie", "tvshow": "tvshow", "episode": "episodedetails"}
_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp")


class NfoData(BaseModel):
    """What a Kodi `.nfo` says about one movie, show or episode."""

    model_config = ConfigDict(frozen=True)

    title: str | None = None
    original_title: str | None = None
    year: int | None = None
    plot: str | None = None
    tmdb_id: int | None = None
    tvdb_id: int | None = None
    imdb_id: str | None = None
    season: int | None = None
    episode: int | None = None
    genres: list[str] = []
    rating: float | None = None


class LocalArt(BaseModel):
    """Artwork files found next to the media (absolute paths)."""

    model_config = ConfigDict(frozen=True)

    poster: Path | None = None
    fanart: Path | None = None
    thumb: Path | None = None
    season_posters: dict[int, Path] = {}


# --- warnings ---------------------------------------------------------------

_warned: set[tuple[str, str]] = set()


def _warn_once(path: Path, reason: str, detail: object = "") -> None:
    """Log one warning per (file, reason), so rescans do not repeat it."""
    key = (str(path), reason)
    if key in _warned:
        return
    if len(_warned) > 10_000:
        _warned.clear()
    _warned.add(key)
    log.warning("library nfo: %s: %s %s", path, reason, detail)


# --- reading ----------------------------------------------------------------

_DECL_ENCODING_RE = re.compile(rb"^\s*<\?xml[^>]*encoding=[\"']([A-Za-z0-9._-]+)[\"']")


def _load(path: Path) -> str | None:
    try:
        with path.open("rb") as fh:
            raw = fh.read(MAX_NFO_BYTES + 1)
    except OSError as exc:
        _warn_once(path, "unreadable", exc)
        return None
    if len(raw) > MAX_NFO_BYTES:
        _warn_once(path, f"larger than {MAX_NFO_BYTES} bytes, skipped")
        return None
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    m = _DECL_ENCODING_RE.match(raw)
    if m:
        try:
            return raw.decode(m.group(1).decode("ascii"))
        except (LookupError, UnicodeDecodeError):
            pass
    return raw.decode("cp1252", errors="replace")


def read_movie_nfo(path: Path) -> NfoData | None:
    """Read a movie `.nfo` (`movie.nfo` or `<name>.nfo`); `None` when absent, broken or not a movie."""
    found = _read(path, "movie")
    return found[0] if found else None


def read_tvshow_nfo(path: Path) -> NfoData | None:
    """Read a `tvshow.nfo`; `None` when absent, broken or not a show."""
    found = _read(path, "tvshow")
    return found[0] if found else None


def read_episode_nfo(path: Path) -> NfoData | None:
    """Read an episode `.nfo`; the first episode when the file describes several."""
    found = _read(path, "episode")
    return found[0] if found else None


def read_episode_nfos(path: Path) -> list[NfoData]:
    """Every `<episodedetails>` in an episode `.nfo` (one per episode of a multi-episode file)."""
    return _read(path, "episode") or []


def _read(path: Path, kind: NfoKind) -> list[NfoData] | None:
    text = _load(path)
    if text is None:
        return None
    if re.search(r"<!(?:DOCTYPE|ENTITY)", text, re.IGNORECASE):
        _warn_once(path, "has a DTD or entity declaration, refused")
        return None

    tag = _ROOT_TAGS[kind]
    start = re.search(rf"<{tag}(?=[\s>/])", text)
    close = f"</{tag}>"
    end = text.rfind(close)
    if start is None:
        if re.search(r"<[A-Za-z]", text):
            _warn_once(path, f"no <{tag}> element")
            return None
        ids = _ids_from_urls(text, kind)
        if not ids:
            # Scene release NFOs (ASCII art, MediaInfo dumps) often name no provider: normal, not a warning.
            log.debug("library nfo: %s: neither XML nor a provider URL", path)
            return None
        return [NfoData.model_validate(ids)]
    if end < start.start():
        _warn_once(path, "broken XML", f"(no {close})")
        return None

    end += len(close)
    # Wrapping allows several roots (multi-episode files); text around the XML may carry a URL.
    try:
        wrapper = ET.fromstring(f"<nfo>{text[start.start() : end]}</nfo>")
    except ET.ParseError as exc:
        _warn_once(path, "broken XML", exc)
        return None
    url_ids = _ids_from_urls(text[: start.start()] + "\n" + text[end:], kind)
    return [_from_element(el, kind, url_ids) for el in wrapper if el.tag == tag]


# --- element fields ---------------------------------------------------------

_IMDB_RE = re.compile(r"^tt\d{5,10}$")


def _text(el: ET.Element, name: str) -> str | None:
    child = el.find(name)
    if child is None or child.text is None:
        return None
    text = child.text.strip()
    return text or None


def _positive_int(value: str | None) -> int | None:
    if value is None:
        return None
    value = value.strip()
    if not value.isdigit():
        return None
    n = int(value)
    return n if n > 0 else None


def _non_negative_int(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        n = int(value.strip())
    except ValueError:
        return None
    return n if n >= 0 else None


def _imdb(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value if _IMDB_RE.match(value) else None


def _year(el: ET.Element) -> int | None:
    for name in ("year", "premiered", "aired", "releasedate"):
        value = _text(el, name)
        if value and (m := re.match(r"^(\d{4})", value)):
            year = int(m.group(1))
            if 1870 <= year <= 2200:
                return year
    return None


def _rating(el: ET.Element) -> float | None:
    candidates: list[str | None] = []
    ratings = el.find("ratings")
    if ratings is not None:
        entries = ratings.findall("rating")
        entries.sort(key=lambda r: r.get("default") != "true")
        candidates.extend(_text(r, "value") for r in entries)
    rating = el.find("rating")
    if rating is not None and len(rating) == 0:
        candidates.append(rating.text)
    for value in candidates:
        try:
            number = float(value) if value else 0.0
        except ValueError:
            continue
        if number > 0:
            return number
    return None


def _genres(el: ET.Element) -> list[str]:
    out: list[str] = []
    for g in el.findall("genre"):
        for part in re.split(r"\s*[/|]\s*", g.text or ""):
            part = part.strip()
            if part and part not in out:
                out.append(part)
    return out


def _ids(el: ET.Element, kind: NfoKind) -> dict[str, int | str]:
    ids: dict[str, int | str] = {}

    def put(key: str, value: int | str | None) -> None:
        if value is not None and key not in ids:
            ids[key] = value

    for uid in el.findall("uniqueid"):
        provider = (uid.get("type") or "").strip().casefold()
        if provider in ("tmdb", "themoviedb"):
            put("tmdb_id", _positive_int(uid.text))
        elif provider in ("tvdb", "thetvdb"):
            put("tvdb_id", _positive_int(uid.text))
        elif provider == "imdb":
            put("imdb_id", _imdb(uid.text))
    put("tmdb_id", _positive_int(_text(el, "tmdbid")))
    put("tvdb_id", _positive_int(_text(el, "tvdbid")))
    put("imdb_id", _imdb(_text(el, "imdbid")) or _imdb(_text(el, "imdb_id")))

    legacy = _text(el, "id")
    if legacy is not None:
        if _imdb(legacy):
            put("imdb_id", legacy)
        elif kind == "movie":
            put("tmdb_id", _positive_int(legacy))
        else:
            put("tvdb_id", _positive_int(legacy))

    if kind == "tvshow":
        guide = el.find("episodeguide")
        if guide is not None:
            for key, value in _episodeguide_ids(guide).items():
                put(key, value)
    return ids


def _episodeguide_ids(guide: ET.Element) -> dict[str, int | str]:
    """Ids from a Kodi `<episodeguide>`: JSON (`{"tvdb": "79168"}`, Kodi 19+) or a legacy TVDB `<url>`."""
    text = "".join(guide.itertext()).strip()
    ids: dict[str, int | str] = {}
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, dict):
            for key, field in (("tvdb", "tvdb_id"), ("tmdb", "tmdb_id")):
                n = _positive_int(str(data.get(key, "")))
                if n is not None:
                    ids[field] = n
            imdb = _imdb(str(data.get("imdb", "")))
            if imdb:
                ids["imdb_id"] = imdb
        return ids
    return _ids_from_urls(text, "tvshow")


def _from_element(el: ET.Element, kind: NfoKind, url_ids: dict[str, int | str]) -> NfoData:
    ids = _ids(el, kind)
    for key, value in url_ids.items():
        ids.setdefault(key, value)
    episodic = kind == "episode"
    return NfoData.model_validate(
        {
            "title": _text(el, "title"),
            "original_title": _text(el, "originaltitle"),
            "year": _year(el),
            "plot": _text(el, "plot") or _text(el, "outline"),
            "season": _non_negative_int(_text(el, "season")) if episodic else None,
            "episode": _non_negative_int(_text(el, "episode")) if episodic else None,
            "genres": _genres(el),
            "rating": _rating(el),
            **ids,
        }
    )


# --- provider URLs ----------------------------------------------------------

_AMP = r"(?:&|&amp;)"
_URL_PATTERNS: dict[NfoKind, list[tuple[str, re.Pattern[str]]]] = {
    "movie": [
        ("tmdb_id", re.compile(r"themoviedb\.org/movie/(\d+)", re.IGNORECASE)),
    ],
    "tvshow": [
        ("tmdb_id", re.compile(r"themoviedb\.org/tv/(\d+)", re.IGNORECASE)),
        (
            "tvdb_id",
            re.compile(
                rf"thetvdb\.com/(?:\S*?[?&;]seriesid=|(?:index\.php)?\?tab=series{_AMP}id=|dereferrer/series/"
                r"|api/[^/\s]+/series/)(\d+)",
                re.IGNORECASE,
            ),
        ),
    ],
    "episode": [
        (
            "tvdb_id",
            re.compile(
                rf"thetvdb\.com/(?:series/[^/\s]+/episodes/|dereferrer/episode/|\S*?tab=episode\S*?{_AMP}id=)(\d+)",
                re.IGNORECASE,
            ),
        ),
    ],
}
_IMDB_URL_RE = re.compile(r"imdb\.com/(?:[a-z]{2}/)?title/(tt\d{5,10})", re.IGNORECASE)


def _ids_from_urls(text: str, kind: NfoKind) -> dict[str, int | str]:
    """Provider ids named by TMDB, TVDB or IMDb URLs in free text, for the given `.nfo` kind."""
    ids: dict[str, int | str] = {}
    for key, pattern in _URL_PATTERNS[kind]:
        m = pattern.search(text)
        if m and (n := _positive_int(m.group(1))) is not None:
            ids[key] = n
    m = _IMDB_URL_RE.search(text)
    if m:
        ids["imdb_id"] = m.group(1)
    return ids


# --- locating sidecars ------------------------------------------------------


def _list_files(directory: Path) -> dict[str, Path]:
    """Files in `directory` keyed by casefolded name; empty when it cannot be listed."""
    try:
        with os.scandir(directory) as it:
            return {e.name.casefold(): Path(e.path) for e in it if e.is_file()}
    except OSError:
        return {}


def find_movie_nfo(media_path: Path) -> Path | None:
    """`<stem>.nfo`, then `<name>.nfo` (`X.mkv.nfo`) next to the movie, else `movie.nfo` (case-insensitive).

    `movie.nfo` only counts outside a bucket folder (`A`, `0-9`), where it
    would describe every loose movie of the bucket.
    """
    files = _list_files(media_path.parent)
    found = files.get(f"{media_path.stem}.nfo".casefold()) or files.get(f"{media_path.name}.nfo".casefold())
    if found is None and not is_bucket_dir(media_path.parent.name):
        found = files.get("movie.nfo")
    return found


def find_episode_nfo(media_path: Path) -> Path | None:
    """`<name>.nfo` next to the episode (case-insensitive)."""
    return _list_files(media_path.parent).get(f"{media_path.stem}.nfo".casefold())


def find_tvshow_nfo(media_path: Path, folder_root: Path) -> Path | None:
    """Nearest `tvshow.nfo` from the episode's folder up to (and including) its series folder.

    The series folder is `parse.series_folder`; a file without one (loose in
    the library folder or in a bucket folder) only looks in its own folder.
    Never above `folder_root`.
    """
    if not media_path.is_relative_to(folder_root):
        return None
    top = series_folder(media_path, folder_root) or media_path.parent
    directory = media_path.parent
    while True:
        found = _list_files(directory).get("tvshow.nfo")
        if found is not None:
            return found
        if directory == top or directory == folder_root or directory == directory.parent:
            return None
        directory = directory.parent


# --- local art --------------------------------------------------------------

_SEASON_POSTER_RE = re.compile(r"^season(?:(\d{1,3})|-specials)-poster\.(?:jpe?g|png|webp)$")


def _pick(files: dict[str, Path], bases: list[str]) -> Path | None:
    for base in bases:
        for ext in _IMAGE_EXTS:
            found = files.get(f"{base}{ext}".casefold())
            if found is not None:
                return found
    return None


def find_local_art(media_path: Path, kind: ArtKind, folder_root: Path | None = None) -> LocalArt:
    """Local artwork for a movie file, an episode file or a series folder (case-insensitive).

    - movie (`media_path` = file): `<name>-poster`, then `poster` / `folder`,
      then `<name>` (a release's `X.jpg` beside `X.mkv`); `<name>-fanart`,
      then `fanart`; `<name>-thumb`. The generic names only count when the
      movie has its own folder (not directly in `folder_root` or in a bucket
      folder such as `A` or `0-9`).
    - episode (`media_path` = file): `<name>-thumb`, else `<name>` as thumb.
    - series (`media_path` = series folder): `poster` / `folder`, `fanart`,
      `seasonNN-poster`, `season-specials-poster`, else `poster` / `folder`
      inside a season folder.

    Extensions: `.jpg`, `.jpeg`, `.png`, `.webp`. An unreadable folder gives
    an empty `LocalArt`.
    """
    if kind == "series":
        return _series_art(media_path)
    files = _list_files(media_path.parent)
    stem = media_path.stem
    if kind == "episode":
        return LocalArt(thumb=_pick(files, [f"{stem}-thumb", stem]))
    parent = media_path.parent
    own_folder = parent != folder_root and not is_bucket_dir(parent.name)
    generic_poster = ["poster", "folder"] if own_folder else []
    generic_fanart = ["fanart"] if own_folder else []
    return LocalArt(
        poster=_pick(files, [f"{stem}-poster", *generic_poster, stem]),
        fanart=_pick(files, [f"{stem}-fanart", *generic_fanart]),
        thumb=_pick(files, [f"{stem}-thumb"]),
    )


def _series_art(series_dir: Path) -> LocalArt:
    files = _list_files(series_dir)
    seasons: dict[int, Path] = {}
    for name, path in sorted(files.items()):
        m = _SEASON_POSTER_RE.match(name)
        if m:
            seasons.setdefault(int(m.group(1)) if m.group(1) else 0, path)
    try:
        with os.scandir(series_dir) as it:
            season_dirs = [(e.name, Path(e.path)) for e in it if e.is_dir()]
    except OSError:
        season_dirs = []
    for name, path in sorted(season_dirs):
        number = season_from_dir(name)
        if number is None or number in seasons:
            continue
        poster = _pick(_list_files(path), ["poster", "folder"])
        if poster is not None:
            seasons[number] = poster
    return LocalArt(
        poster=_pick(files, ["poster", "folder"]),
        fanart=_pick(files, ["fanart"]),
        season_posters=seasons,
    )
