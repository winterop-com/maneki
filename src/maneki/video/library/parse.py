"""File name parsing for the media library, on top of guessit.

Pure functions: nothing here touches the filesystem. `parse_movie` and
`parse_episode` turn a media path (plus the configured library folder it
lives in) into a `ParsedMovie` / `ParsedEpisode`; `fallback_key` builds the
normalized key unmatched items group by; `is_extra` flags samples, trailers
and extras the scanner skips.

Folder names carry most of the identity in a Plex/Kodi-style library
(`Movies/Title (Year)/file.mkv`, `TV/Show (Year)/Season 01/file.mkv`), so:

- Bucket folders (`A`, `0-9`, `#`, `A-C`) that group a library alphabetically
  are transparent: they never name a movie or a show (`is_bucket_dir`).
- Movies use the nearest movie folder when the file name is uninformative
  (`movie.mkv`, MakeMKV `title_t00.mkv`, obfuscated release names without a
  year). A collection folder (`007.Complete.Set.1962-2015`, `Trilogy`, `Box
  Set`) holds several movies and never names the one inside. When file and
  folder name the same year, the folder's title wins over a different file
  title if the movie folder sits in a collection folder (`3.Goldfinger.1964`,
  its numbered prefix dropped, over `007.James.Bond.Goldfinger.1964`) or if
  one title runs inside the other (`Kick-Ass 2 (2013)` over guessit's `Ass 2`).
- Episodes take the series title and year from the series folder (the first
  non-bucket folder under the library folder, `series_folder`) whenever there
  is one, so every file of a show groups under the same key even when file
  names disagree; the season falls back to the season folder (`Season 01`,
  `Specials`).
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Mapping
from pathlib import PurePath
from typing import Any, Literal

from guessit import guessit
from pydantic import BaseModel, ConfigDict

log = logging.getLogger(__name__)

FallbackKind = Literal["movie", "series", "episode"]


class ParsedMovie(BaseModel):
    """What a movie file name (and its folder) says about the movie."""

    model_config = ConfigDict(frozen=True)

    title: str
    year: int | None = None
    edition: str | None = None
    part: int | None = None

    def fallback_key(self) -> str:
        """Key an unmatched movie groups by: `movie:<title>:<year or ->`."""
        return fallback_key("movie", self.title, year=self.year)


class ParsedEpisode(BaseModel):
    """What an episode file name (and its folders) says about the episode.

    `episodes` holds every episode number of a multi-episode file
    (`S01E01E02`, `S01E01-E03`). `absolute` is true when no season could be
    found anywhere (anime `Show - 1071.mkv`); `season` is then `None`.
    """

    model_config = ConfigDict(frozen=True)

    series_title: str
    season: int | None
    episodes: list[int]
    year: int | None = None
    episode_title: str | None = None
    absolute: bool = False

    def series_key(self) -> str:
        """Key the unmatched series of this episode groups by."""
        return fallback_key("series", self.series_title, year=self.year)

    def episode_keys(self) -> list[str]:
        """One key per episode number in the file."""
        return [
            fallback_key("episode", self.series_title, year=self.year, season=self.season, episode=n)
            for n in self.episodes
        ]


# --- fallback keys ----------------------------------------------------------

_TOKEN_RE = re.compile(r"[^\W_]+")


def normalize_title(text: str) -> str:
    """NFKD, strip accents, casefold, alphanumeric tokens joined by one space."""
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(_TOKEN_RE.findall(stripped.casefold()))


def fallback_key(
    kind: FallbackKind,
    title: str,
    *,
    year: int | None = None,
    season: int | None = None,
    episode: int | None = None,
) -> str:
    """Normalized key for an item that has no provider id yet.

    - movie: `movie:<title>:<year or ->`
    - series: `series:<title>`
    - episode: `episode:<series title>:S<ss>E<ee>`, or `episode:<series title>:A<ee>`
      for an absolute-numbered episode (`season=None`).

    For series and episodes a known year is folded into the title
    (`series:doctor who 2005`), so remakes that share a title
    (`Show (2005)` vs `Show (2014)`) never merge while unmatched.
    """
    if kind == "movie":
        return f"movie:{normalize_title(title)}:{year if year is not None else '-'}"
    ident = normalize_title(title if year is None else f"{title} {year}")
    if kind == "series":
        return f"series:{ident}"
    if episode is None:
        raise ValueError("episode fallback key needs an episode number")
    if season is None:
        return f"episode:{ident}:A{episode:02d}"
    return f"episode:{ident}:S{season:02d}E{episode:02d}"


# --- library layout ---------------------------------------------------------

# `A`, `7`, `Ø`, `#`, `_`, `0-9`, `A-C`: alphabetical grouping folders.
_BUCKET_RE = re.compile(r"^(?:[^\W_]|[#_]|[^\W_]\s*-\s*[^\W_])$")


def is_bucket_dir(name: str) -> bool:
    """True for a grouping folder (`A`, `0-9`, `#`, `_`, `A-C`) that never names a movie or a show."""
    return bool(_BUCKET_RE.match(name.strip()))


# --- extras -----------------------------------------------------------------

_EXTRA_DIRS = frozenset(
    {
        "extras",
        "extra",
        "featurettes",
        "behind the scenes",
        "trailers",
        "deleted scenes",
        "interviews",
        "scenes",
        "shorts",
        "other",
        "sample",
        "samples",
    }
)
# Plex local-extra suffixes (`Movie (2019)-trailer.mkv`).
_EXTRA_SUFFIX_RE = re.compile(
    r"-(?:trailer|sample|behindthescenes|deleted|featurette|interview|scene|short|other|extra)$",
    re.IGNORECASE,
)
# `sample.mkv`, `grp-movie-sample.mkv`, `sample-grp-movie.mkv`; never `Sample Size (2020).mkv`.
_SAMPLE_STEM_RE = re.compile(r"(?:^|[\s._-])sample$|^sample[._-]", re.IGNORECASE)


def is_extra(path: PurePath, folder_root: PurePath | None = None) -> bool:
    """True for samples, trailers and extras the library ignores.

    Matches sample files (`sample.mkv`, `movie-sample.mkv`), Plex extra
    suffixes (`-trailer`, `-featurette`, ...) and files inside extras
    folders (`Extras`, `Featurettes`, `Behind The Scenes`, `Trailers`,
    `Sample`, ...). With `folder_root`, every folder below the movie or
    series folder counts, but that first folder itself (and any bucket folder
    above it) never does, so a show called `Extras` still indexes. Without
    `folder_root` only the parent folder counts, so a volume called `Other`
    is not an extras folder.
    """
    stem = path.stem
    if _SAMPLE_STEM_RE.search(stem) or _EXTRA_SUFFIX_RE.search(stem):
        return True
    if folder_root is not None and _is_relative(path, folder_root):
        dirs = _rel_dirs(path, folder_root)
        while dirs and is_bucket_dir(dirs[0]):
            dirs = dirs[1:]
        dirs = dirs[1:]
    else:
        dirs = [path.parent.name]
    return any(d.strip().casefold() in _EXTRA_DIRS for d in dirs)


# --- shared helpers ---------------------------------------------------------

_ID_TAG_RE = re.compile(r"\s*[\[{](?:tmdb|tvdb|imdb)(?:id)?[-=][^\]}]*[\]}]", re.IGNORECASE)
_TITLE_YEAR_RE = re.compile(r"^(?P<title>.+?)\s*\((?P<year>(?:19|20)\d{2})\)(?:\s*[\[{].*)?$")
_SEASON_DIR_RE = re.compile(
    r"^(?:season|series|saison|staffel|temporada|stagione|s)[\s._-]*(?P<n>\d{1,4})(?:[\s._-].*)?$",
    re.IGNORECASE,
)
_SPECIALS_DIR_RE = re.compile(r"^(?:season[\s._-]*)?specials?$", re.IGNORECASE)
_DISC_DIR_RE = re.compile(r"^(?:cd|dvd|disc|disk|part|pt)[\s._-]*\d{1,2}$", re.IGNORECASE)
# A folder that holds several movies: `007.Complete.Set.1962-2015`, `Alien Quadrilogy`, `Box Set`.
_COLLECTION_RE = re.compile(
    r"(?:^|[\s._-])(?:complete[\s._-]*(?:set|collection)|collection|box[\s._-]*set|boxset|trilogy|quadrilogy"
    r"|pentalogy|hexalogy|anthology)(?=$|[\s._\-\[(])|(?:19|20)\d{2}[\s._]*-[\s._]*(?:19|20)\d{2}",
    re.IGNORECASE,
)
_GENERIC_TITLES = frozenset(
    {"movie", "film", "video", "feature", "main", "main feature", "title", "untitled", "default", "sample"}
)
# MakeMKV rips: `title_t00.mkv`, `MOVIE_NAME_t03.mkv`, `VTS_01_1.VOB`.
_MAKEMKV_STEM_RE = re.compile(r"(?:^|_)t\d{2}$|^title[\s_]*\d{1,3}$|^vts_\d{2}_\d$", re.IGNORECASE)
# A box set's movie folders carry their place in the set: `3.Goldfinger.1964`, `23. Quantum.of.Solace.2008`.
_SET_NUMBER_RE = re.compile(r"^\d{1,3}[.)_-]\s*(?=\S)")
# guessit keys that mark a folder name as a release name rather than a clean title.
_RELEASE_KEYS = ("season", "episode", "screen_size", "source", "video_codec", "audio_codec", "release_group")
_SXXEYY_RE = re.compile(r"(?i)(?:\bs\d{1,4}[\s._-]*e\d)|(?:\b\d{1,2}x\d{2,3}\b)")
_ANIME_RE = re.compile(r"^\[[^\]]+\]|\s-\s\d{2,4}(?:v\d+)?(?=$|[\s\[(._])")
_LEADING_EPISODE_RE = re.compile(
    r"^\s*(?:s\d{1,4}[\s._-]*e(?P<a>\d{1,4})|\d{1,2}x(?P<b>\d{2,3})|(?:e|ep|episode)[\s._-]*(?P<c>\d{1,4})|(?P<d>\d{1,4}))"
    r"(?=$|[\s._-])",
    re.IGNORECASE,
)


def _is_relative(path: PurePath, root: PurePath) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _rel_dirs(path: PurePath, folder_root: PurePath | None) -> list[str]:
    """Directory names between `folder_root` and the file (all parents without a root)."""
    if folder_root is not None and _is_relative(path, folder_root):
        return list(path.relative_to(folder_root).parts[:-1])
    return [p for p in path.parent.parts if p not in ("", "/", path.anchor)]


def _guess(name: str, kind: Literal["movie", "episode"], **options: Any) -> Mapping[str, Any]:
    try:
        result: Mapping[str, Any] = guessit(name, {"type": kind, **options})
        return result
    except Exception:  # noqa: BLE001 - guessit raises its own errors on odd input; parse what we can
        log.warning("library parse: guessit failed on %r", name, exc_info=True)
        return {}


def _first_int(value: Any) -> int | None:
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, bool):
        return None
    return value if isinstance(value, int) else None


def _int_list(value: Any) -> list[int]:
    items = value if isinstance(value, list) else [value]
    out: list[int] = []
    for v in items:
        if isinstance(v, int) and not isinstance(v, bool) and v not in out:
            out.append(v)
    return sorted(out)


def _text(value: Any) -> str | None:
    if isinstance(value, list):
        value = " ".join(str(v) for v in value if v)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _is_generic(title: str | None, stem: str) -> bool:
    """A file name that does not name the movie (`movie.mkv`, MakeMKV `title_t00.mkv`)."""
    if title is None or _MAKEMKV_STEM_RE.search(stem):
        return True
    norm = normalize_title(title)
    return not norm or norm in _GENERIC_TITLES


def _starts_with_episode(stem: str, episodes: list[int]) -> bool:
    """True when the file name opens with its own episode number (`02 - Title`, `S01E02 - Title`).

    The leading number must be one of the parsed episodes, so a show named
    with digits (`24.S01E01`, `1883.S01E01`) still keeps its title.
    """
    m = _LEADING_EPISODE_RE.match(stem)
    if m is None:
        return False
    number = next(g for g in m.groups() if g is not None)
    return int(number) in episodes


def _parse_folder(name: str, kind: Literal["movie", "episode"]) -> tuple[str | None, int | None]:
    """Title and year from a movie or series folder name.

    `Title (Year)` is taken literally; a release-style name
    (`Show.Name.S01.1080p.WEB-GRP`) goes through guessit; any other name is
    the title as written (`The Office (US)`, `Breaking Bad`).
    """
    clean = _ID_TAG_RE.sub("", name).strip()
    if not clean:
        return None, None
    m = _TITLE_YEAR_RE.match(clean)
    if m:
        return m.group("title").strip(), int(m.group("year"))
    guess = _guess(clean, kind)
    if any(k in guess for k in _RELEASE_KEYS) or re.search(r"\w\.\w", clean):
        title = _text(guess.get("title"))
        if title and kind == "episode":
            title = _with_country(title, guess)
        return title, _first_int(guess.get("year"))
    return clean, None


def _with_country(title: str, guess: Mapping[str, Any]) -> str:
    """`The.Office.US` -> `The Office (US)`, so it keys like a `The Office (US)` folder."""
    country = guess.get("country")
    if country is None:
        return title
    code = getattr(country, "alpha2", None) or str(country)
    return f"{title} ({code})"


# --- movies -----------------------------------------------------------------


def _movie_folder(path: PurePath, folder_root: PurePath | None) -> tuple[str, bool] | None:
    """Nearest folder above the file that names the movie (skipping `CD1`-style disc folders).

    A bucket folder (`A`, `0-9`) or a collection folder (`Complete.Set`)
    names no movie, and nothing above it does either. The flag tells whether
    the movie folder sits in a collection folder.
    """
    dirs = [name for name in _rel_dirs(path, folder_root) if not _DISC_DIR_RE.match(name)]
    if not dirs or is_bucket_dir(dirs[-1]) or _COLLECTION_RE.search(dirs[-1]):
        return None
    in_collection = len(dirs) > 1 and _COLLECTION_RE.search(dirs[-2]) is not None
    return dirs[-1], in_collection


def _runs_inside(a: str, b: str) -> bool:
    """True when the words of one title are a run of consecutive words of the other."""
    short, long = sorted((normalize_title(a).split(), normalize_title(b).split()), key=len)
    return bool(short) and any(long[i : i + len(short)] == short for i in range(len(long) - len(short) + 1))


def _same_words(a: str | None, b: str | None) -> bool:
    return a is not None and b is not None and normalize_title(a) == normalize_title(b)


def parse_movie(path: PurePath, folder_root: PurePath | None = None) -> ParsedMovie:
    """Parse a movie file path.

    Args:
        path: The media file.
        folder_root: The configured library folder the file lives under. The
            folder itself never names a movie; without it every parent may.
    """
    name = _ID_TAG_RE.sub("", path.name)
    guess = _guess(name, "movie")
    title = _text(guess.get("title"))
    year = _first_int(guess.get("year"))
    edition_raw = guess.get("edition")
    edition = ", ".join(str(e) for e in edition_raw) if isinstance(edition_raw, list) else _text(edition_raw)
    part = _first_int(guess.get("part")) or _first_int(guess.get("cd"))

    found = _movie_folder(path, folder_root)
    if found is not None:
        folder, in_collection = found
        folder_title, folder_year = _parse_folder(folder, "movie")
        if in_collection and _SET_NUMBER_RE.match(folder) and not _same_words(folder_title, title):
            # `3.Goldfinger.1964`: the number is the movie's place in the set, unless the
            # file name starts with it too (`2.Fast.2.Furious.2003`).
            folder_title, folder_year = _parse_folder(_SET_NUMBER_RE.sub("", folder), "movie")
        file_uninformative = _is_generic(title, path.stem)
        # Same year, other words: the folder names this movie better than a scene file name does.
        better_folder = (
            folder_title is not None
            and title is not None
            and year is not None
            and folder_year == year
            and not _same_words(folder_title, title)
            and (in_collection or _runs_inside(folder_title, title))
        )
        if folder_title and (file_uninformative or (year is None and folder_year is not None) or better_folder):
            title = folder_title
            year = folder_year if folder_year is not None else year

    return ParsedMovie(title=title or path.stem, year=year, edition=edition or None, part=part)


# --- episodes ---------------------------------------------------------------


def season_from_dir(name: str) -> int | None:
    """Season number named by a season folder (`Season 01`, `S2`, `Specials` -> 0), else `None`."""
    if _SPECIALS_DIR_RE.match(name.strip()):
        return 0
    m = _SEASON_DIR_RE.match(name.strip())
    return int(m.group("n")) if m else None


def _season_dir_index(dirs: list[str]) -> int | None:
    """Index of the innermost season folder (`Season 01`, `Specials`) in `dirs`."""
    for i in range(len(dirs) - 1, -1, -1):
        if season_from_dir(dirs[i]) is not None:
            return i
    return None


def _series_dir_index(dirs: list[str], season_dir_index: int | None) -> int | None:
    """Index of the series folder in `dirs` (relative to the library folder).

    The series folder is the first non-bucket folder above the season folder;
    `-1` means the library folder itself is the show (`<library>/Season 01/...`);
    `None` means the file has no series folder (loose in the library or a bucket).
    """
    candidates = dirs if season_dir_index is None else dirs[:season_dir_index]
    for i, name in enumerate(candidates):
        if not is_bucket_dir(name):
            return i
    if season_dir_index is not None and not candidates:
        return -1
    return None


def series_folder[P: PurePath](path: P, folder_root: P) -> P | None:
    """The series folder of an episode file under a series library folder.

    The first non-bucket folder under `folder_root` (`SERIES/F/Fallout 2024`
    for `SERIES/F/Fallout 2024/Season 2/x.mkv`); `folder_root` itself for
    `<library>/Season 01/x.mkv`; `None` for a file outside `folder_root` or
    loose in it or in a bucket folder.
    """
    if not _is_relative(path, folder_root):
        return None
    dirs = _rel_dirs(path, folder_root)
    index = _series_dir_index(dirs, _season_dir_index(dirs))
    if index is None:
        return None
    return folder_root if index < 0 else folder_root.joinpath(*dirs[: index + 1])


def parse_episode(path: PurePath, folder_root: PurePath | None = None) -> ParsedEpisode | None:
    """Parse an episode file path; `None` when no episode number can be found.

    Args:
        path: The media file.
        folder_root: The configured series library folder. The series folder
            under it (`series_folder`) wins over the file name for the series
            title and year; without it the file name wins and the nearest
            non-bucket parent folder only fills in what the file lacks.
    """
    name = _ID_TAG_RE.sub("", path.name)
    stem = _ID_TAG_RE.sub("", path.stem)
    options: dict[str, Any] = {}
    if _ANIME_RE.search(stem) and not _SXXEYY_RE.search(stem):
        # `Show - 1071` is absolute episode 1071, not season 10 episode 71.
        options["episode_prefer_number"] = True
    guess = _guess(name, "episode", **options)

    episodes = _int_list(guess.get("episode"))
    if not episodes:
        episodes = _int_list(guess.get("absolute_episode"))
    if not episodes:
        return None

    dirs = _rel_dirs(path, folder_root)
    season_dir_index = _season_dir_index(dirs)
    season = _first_int(guess.get("season"))
    if season is None and season_dir_index is not None:
        season = season_from_dir(dirs[season_dir_index])

    file_title = _text(guess.get("title"))
    episode_title = _text(guess.get("episode_title"))
    if file_title and _starts_with_episode(stem, episodes):
        # `02 - The Second One.mkv`: the only title is the episode's.
        episode_title = episode_title or file_title
        file_title = None
    if file_title:
        file_title = _with_country(file_title, guess)

    series_dir: str | None = None
    rooted = folder_root is not None and _is_relative(path, folder_root)
    if rooted and folder_root is not None:
        index = _series_dir_index(dirs, season_dir_index)
        if index is not None:
            # `-1`: `<library>/Season 01/S01E02.mkv`, the library folder is the show itself.
            series_dir = folder_root.name if index < 0 else dirs[index]
    else:
        candidates = dirs[:season_dir_index] if season_dir_index is not None else dirs
        named = [d for d in candidates if not is_bucket_dir(d)]
        series_dir = named[-1] if named else None

    series_title: str | None = None
    year: int | None = None
    if series_dir is not None and (rooted or not file_title):
        series_title, year = _parse_folder(series_dir, "episode")
    if not series_title:
        series_title = file_title
        year = _first_int(guess.get("year"))
    if not series_title:
        parent = path.parent.name
        series_title = series_dir or (parent if parent and not is_bucket_dir(parent) else path.stem)

    return ParsedEpisode(
        series_title=series_title,
        season=season,
        episodes=episodes,
        year=year,
        episode_title=episode_title,
        absolute=season is None,
    )
