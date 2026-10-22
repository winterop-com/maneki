"""Match library items to TMDB (movies) and TVDB (series) and fill metadata, credits and artwork.

`enrich_pending` is the background pass after a scan; `search_candidates`,
`apply_match` and `clear_match` serve the admin fix-match dialog. All calls
block (HTTP, disk); the server runs them in a thread.

Matching rules:

- A pinned provider id (from an `.nfo`, a manual match, or an earlier match)
  is looked up directly; a movie with only an IMDb id goes through TMDB's
  `find`. `nfo` and `manual` items are never searched.
- Otherwise the provider is searched with the parsed title and year. A
  series takes only the top candidate. A movie checks the first
  `MOVIE_CANDIDATES` candidates whose year agrees, in TMDB's order, and takes
  the first whose title matches: the `year` filter matches any release date,
  so a re-release can rank an older film of the same name first, and a
  making-of documentary can rank above the film. The candidate's title (or
  original title, or for a movie one of TMDB's alternative titles: `The
  Brothers Grimsby` for `Grimsby`, `X-Men 2` for `X2`) must equal the parsed
  one after `normalize_title`, with apostrophes dropped first (scene names
  write `Dont`, `Salems`), a leading article ("The Matrix", "Matrix, The")
  and `&`/`and` aside, and the years must be within one when both are known.
  An unmatched movie whose file now parses to another title (the parse rules
  changed since its scan) is searched once more with that title. Anything
  else stays `unmatched` on its fallback key; the lookup is retried after
  `RETRY_UNMATCHED_S`.
- A provider id that already belongs to another item merges the matched item
  into it (`LibraryDB.merge_items`: sources, credits and progress move).

Provider trouble never raises out of `enrich_pending`: no key or an offline
host skips that provider for the run, `ProviderAuthError` disables it for the
rest of the run, `ProviderError` leaves the item for the next run.

Artwork: posters and backdrops of movies and series, season posters and
episode stills go through `artwork.fetch_artwork` into `artwork_dir(settings)`. Local
sidecar art (`nfo.find_local_art`) wins over provider art. Cast profile photos
are not downloaded: up to 20 extra images per title would multiply the first
scan's downloads for a picture the detail page can do without, so
`Credit.profile` stays empty. Without a provider key an item still gets its
local art once.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Literal

import httpx2 as httpx
from pydantic import BaseModel, ConfigDict, Field

from maneki.throttled_http import get_client, user_agent
from maneki.video.library import nfo
from maneki.video.library.artwork import ArtworkError, artwork_key, fetch_artwork
from maneki.video.library.config import LibrarySettings, artwork_dir
from maneki.video.library.db import LibraryDB, LibraryDBError
from maneki.video.library.models import (
    Credit,
    CreditRole,
    Item,
    ItemKind,
    ItemUpdate,
    LibraryFolder,
    MatchState,
    Progress,
    SourceState,
)
from maneki.video.library.parse import normalize_title, parse_episode, parse_movie, series_folder
from maneki.video.library.providers import tmdb, tvdb
from maneki.video.library.providers.models import (
    MatchCandidate,
    ProviderAuthError,
    ProviderCredit,
    ProviderEpisode,
    ProviderError,
    ProviderMovie,
    ProviderName,
    ProviderSeries,
)
from maneki.video.library.providers.tmdb import TmdbClient
from maneki.video.library.providers.tvdb import TvdbClient

log = logging.getLogger(__name__)

type ArtField = Literal["poster", "backdrop", "still"]

# A title that found no acceptable candidate is searched again after a week.
RETRY_UNMATCHED_S = 7 * 24 * 3600.0
# A movie search checks this many candidates whose year agrees (one detail request each) for a title match.
MOVIE_CANDIDATES = 3

_PROVIDER_OF: dict[ItemKind, ProviderName] = {ItemKind.MOVIE: "tmdb", ItemKind.SERIES: "tvdb"}
_ARTICLES = frozenset({"the", "a", "an"})
_TRAILING_ARTICLE_RE = re.compile(r",\s*(?:the|a|an)\s*$", re.IGNORECASE)
# `Don't` and `Dont` are one title: scene release names drop the apostrophe.
_APOSTROPHE_RE = re.compile(r"['\u2018\u2019\u02bc`]")
# `Fallout 2024`: a series folder that carries its year without brackets.
_TRAILING_YEAR = re.compile(r"(?P<title>.+?)\s+(?P<year>(?:19|20)\d{2})")


class EnrichReport(BaseModel):
    """What one `enrich_pending` run did.

    `matched`: movies and series that got provider metadata. `unmatched`:
    looked up without an acceptable result (retried after `RETRY_UNMATCHED_S`).
    `failed`: provider errors, retried next run. `artwork` / `artwork_failed`:
    images stored / images that could not be fetched. `providers_disabled`:
    providers not used this run, with the reason per provider in `messages`.
    """

    model_config = ConfigDict(frozen=True)

    matched: int = 0
    unmatched: int = 0
    failed: int = 0
    artwork: int = 0
    artwork_failed: int = 0
    providers_disabled: list[str] = Field(default_factory=list)
    messages: list[str] = Field(default_factory=list)
    duration_s: float = 0.0


class MatchError(ValueError):
    """A fix-match request that cannot be applied (unknown item, wrong provider, unknown provider id)."""


class _Tally(BaseModel):
    """Mutable counters of a run, frozen into `EnrichReport` at the end."""

    matched: int = 0
    unmatched: int = 0
    failed: int = 0
    artwork: int = 0
    artwork_failed: int = 0
    providers_disabled: list[str] = Field(default_factory=list)
    messages: list[str] = Field(default_factory=list)

    def disable(self, provider: ProviderName, reason: str) -> None:
        if provider not in self.providers_disabled:
            self.providers_disabled.append(provider)
            self.messages.append(f"{provider}: {reason}")


class _ArtJob(BaseModel):
    """One artwork field of one item and where to get it, best source first."""

    model_config = ConfigDict(frozen=True)

    item_id: int
    field: ArtField
    sources: list[Path | str]


def _http_client() -> httpx.Client:
    """The HTTP client the provider clients and artwork downloads share for one call."""
    return get_client(user_agent("video"))


def _tmdb_client(settings: LibrarySettings, http: httpx.Client) -> TmdbClient | None:
    key = (settings.tmdb_api_key or "").strip()
    return TmdbClient(key, client=http) if key else None


def _tvdb_client(settings: LibrarySettings, http: httpx.Client) -> TvdbClient | None:
    key = (settings.tvdb_api_key or "").strip()
    return TvdbClient(key, settings.tvdb_pin or None, client=http) if key else None


# -- title rules -----------------------------------------------------------------


def _canonical_title(text: str) -> str:
    """`normalize_title` without apostrophes, `&` read as `and`, one leading (or `, The` trailing) article dropped."""
    trailing = _TRAILING_ARTICLE_RE.search(text) is not None
    words = normalize_title(_APOSTROPHE_RE.sub("", text).replace("&", " and ")).split()
    if len(words) > 1 and words[0] in _ARTICLES:
        words = words[1:]
    elif trailing and len(words) > 1 and words[-1] in _ARTICLES:
        words = words[:-1]
    return " ".join(words)


def _same_title(parsed: str, provider: str | None) -> bool:
    return bool(provider) and _canonical_title(parsed) == _canonical_title(provider or "")


def _year_ok(parsed: int | None, provider: int | None) -> bool:
    return parsed is None or provider is None or abs(parsed - provider) <= 1


# -- file locations --------------------------------------------------------------


class _Paths:
    """Media file paths of items, with the folder rows cached for one call."""

    def __init__(self, db: LibraryDB) -> None:
        self._db = db
        self._folders: dict[int, LibraryFolder | None] = {}

    def of(self, item_id: int, *, connected_only: bool) -> list[tuple[Path, Path]]:
        """(file, folder root) of the item's sources, connected ones first."""
        out: list[tuple[Path, Path]] = []
        sources = sorted(self._db.item_sources(item_id), key=lambda s: s.state is not SourceState.CONNECTED)
        for source in sources:
            if connected_only and source.state is not SourceState.CONNECTED:
                continue
            if source.folder_id not in self._folders:
                self._folders[source.folder_id] = self._db.get_folder(source.folder_id)
            folder = self._folders[source.folder_id]
            if folder is not None:
                root = Path(folder.path)
                out.append((root / source.rel_path, root))
        return out

    def first(self, item_id: int, *, connected_only: bool) -> tuple[Path, Path] | None:
        found = self.of(item_id, connected_only=connected_only)
        return found[0] if found else None

    def first_episode(self, series: Item, *, connected_only: bool) -> tuple[Path, Path] | None:
        """A source of any episode of the series."""
        for season in self._db.children(series.id):
            for episode in self._db.children(season.id):
                found = self.first(episode.id, connected_only=connected_only)
                if found is not None:
                    return found
        return None


# -- artwork ---------------------------------------------------------------------


def _job(item_id: int, field: ArtField, *sources: Path | str | None) -> list[_ArtJob]:
    found = [s for s in sources if s is not None]
    return [_ArtJob(item_id=item_id, field=field, sources=found)] if found else []


def _run_artwork(
    db: LibraryDB, jobs: list[_ArtJob], dest: Path, http: httpx.Client, tally: _Tally, progress: Progress | None
) -> None:
    total = len(jobs)
    _report(progress, "artwork", 0, total)
    for done, job in enumerate(jobs, 1):
        for source in job.sources:
            try:
                key = fetch_artwork(source, artwork_key(source), dest, client=http)
            except ArtworkError as exc:
                tally.artwork_failed += 1
                log.info("library metadata: %s", exc)
                continue
            try:
                item = db.get_item(job.item_id)
                if item is not None and getattr(item, job.field) != key:
                    db.update_item(job.item_id, ItemUpdate.model_validate({job.field: key}))
            except LibraryDBError:
                pass  # the item went away (merged or removed) since the job was queued
            tally.artwork += 1
            break
        _report(progress, "artwork", done, total)


def _report(progress: Progress | None, phase: str, done: int, total: int) -> None:
    if progress is not None:
        progress(phase, done, total)


# -- one item --------------------------------------------------------------------


def _credits(credits: Iterable[ProviderCredit]) -> list[Credit]:
    return [Credit(person=c.person, role=CreditRole(c.role), character=c.character, ord=c.order) for c in credits]


def _state_after_match(item: Item) -> MatchState:
    return MatchState.MATCHED if item.match_state is MatchState.UNMATCHED else item.match_state


class _Enricher:
    """Matching and metadata writes for one call, sharing clients, paths and counters."""

    def __init__(
        self,
        db: LibraryDB,
        *,
        tmdb_client: TmdbClient | None,
        tvdb_client: TvdbClient | None,
        tally: _Tally,
        now: float,
    ) -> None:
        self.db = db
        self.tmdb = tmdb_client
        self.tvdb = tvdb_client
        self.tally = tally
        self.now = now
        self.paths = _Paths(db)

    # -- identity ---------------------------------------------------------------

    def settle(self, item: Item, provider_id: int) -> Item:
        """Give the item its provider id, or merge it into the item that already has it; returns the survivor."""
        movie = item.kind is ItemKind.MOVIE
        existing = self.db.find_item(
            item.kind, tmdb_id=provider_id if movie else None, tvdb_id=None if movie else provider_id
        )
        if existing is not None and existing.id != item.id:
            log.info(
                "library metadata: merging item %d into %d (same provider id %d)", item.id, existing.id, provider_id
            )
            return self.db.merge_items(item.id, existing.id)
        if (item.tmdb_id if movie else item.tvdb_id) == provider_id:
            return item
        update = ItemUpdate(tmdb_id=provider_id) if movie else ItemUpdate(tvdb_id=provider_id)
        return self.db.update_item(item.id, update)

    # -- movies -----------------------------------------------------------------

    def lookup_movie(self, client: TmdbClient, item: Item) -> ProviderMovie | None:
        if item.tmdb_id is not None:
            return client.movie(item.tmdb_id)
        if item.imdb_id is not None:
            found = client.find_by_imdb(item.imdb_id)
            if found is not None:
                return client.movie(found.provider_id)
        if item.match_state is not MatchState.UNMATCHED:
            return None  # nfo and manual items are never searched
        record = self._search_movie(client, item.title, item.year)
        if record is None:
            # The title was stored by an older scan; the file may parse better under today's rules.
            source = self.paths.first(item.id, connected_only=False)
            parsed = parse_movie(*source) if source is not None else None
            if parsed is not None and (_canonical_title(parsed.title), parsed.year) != (
                _canonical_title(item.title),
                item.year,
            ):
                record = self._search_movie(client, parsed.title, parsed.year)
        return record

    def _search_movie(self, client: TmdbClient, title: str, year: int | None) -> ProviderMovie | None:
        dated = [c for c in client.search_movie(title, year) if _year_ok(year, c.year)]
        for candidate in dated[:MOVIE_CANDIDATES]:
            record = client.movie(candidate.provider_id)
            if record is None:
                continue
            names = [candidate.title, record.original_title, *record.alternative_titles]
            if any(_same_title(title, name) for name in names):
                return record
        return None

    def apply_movie(self, item: Item, record: ProviderMovie) -> list[_ArtJob]:
        target = self.settle(item, record.tmdb_id)
        overlay = self._nfo(target)
        self.db.replace_credits(target.id, _credits(record.credits))
        self.db.update_item(
            target.id,
            ItemUpdate(
                title=overlay.title or record.title,
                original_title=overlay.original_title or record.original_title,
                year=overlay.year or record.year,
                overview=overlay.plot or record.overview,
                genres=overlay.genres or record.genres,
                rating=overlay.rating if overlay.rating is not None else record.rating,
                imdb_id=record.imdb_id or target.imdb_id,
                runtime_s=record.runtime_s,
                match_state=_state_after_match(target),
                metadata_at=self.now,
            ),
            now=self.now,
        )
        self.db.set_metadata_attempted([target.id], None)
        return self.movie_art(target, poster_url=record.poster_url, backdrop_url=record.backdrop_url)

    def movie_art(self, item: Item, *, poster_url: str | None = None, backdrop_url: str | None = None) -> list[_ArtJob]:
        local = nfo.LocalArt()
        found = self.paths.first(item.id, connected_only=True)
        if found is not None:
            local = nfo.find_local_art(found[0], "movie", found[1])
        self.db.set_art_checked([item.id], self.now)
        return _job(item.id, "poster", local.poster, poster_url) + _job(item.id, "backdrop", local.fanart, backdrop_url)

    # -- series -----------------------------------------------------------------

    def lookup_series(self, client: TvdbClient, item: Item) -> ProviderSeries | None:
        if item.tvdb_id is not None:
            return client.series(item.tvdb_id)
        if item.match_state is not MatchState.UNMATCHED:
            return None  # nfo and manual items are never searched (TVDB has no IMDb lookup in the client)
        record = self._search_series(client, item.title, item.year)
        if record is None and item.year is None:
            # Folders like `Fallout 2024` keep the year in the title; the full name is
            # searched first so titles such as `1883` or `Blade Runner 2049` still win.
            split = _TRAILING_YEAR.fullmatch(item.title)
            if split is not None:
                record = self._search_series(client, split["title"], int(split["year"]))
        return record

    def _search_series(self, client: TvdbClient, title: str, year: int | None) -> ProviderSeries | None:
        candidates = client.search_series(title, year)
        if not candidates or not _year_ok(year, candidates[0].year):
            return None
        top = candidates[0]
        record = client.series(top.provider_id)
        if record is None:
            return None
        if _same_title(title, top.title) or _same_title(title, record.original_title):
            return record
        return None

    def apply_series(self, item: Item, record: ProviderSeries, episodes: list[ProviderEpisode]) -> list[_ArtJob]:
        target = self.settle(item, record.tvdb_id)
        overlay = self._nfo(target)
        self.db.replace_credits(target.id, _credits(record.credits))
        self.db.update_item(
            target.id,
            ItemUpdate(
                title=overlay.title or record.title,
                original_title=overlay.original_title or record.original_title,
                year=overlay.year or record.year,
                overview=overlay.plot or record.overview,
                genres=overlay.genres or record.genres,
                rating=overlay.rating if overlay.rating is not None else record.rating,
                imdb_id=record.imdb_id or target.imdb_id,
                tmdb_id=record.tmdb_id,
                runtime_s=record.runtime_s,
                match_state=_state_after_match(target),
                metadata_at=self.now,
            ),
            now=self.now,
        )
        self.db.set_metadata_attempted([target.id], None)
        seasons = {s.season_no: s for s in record.seasons}
        by_number = {(e.season_no, e.episode_no): e for e in episodes}
        known_seasons = set(seasons) | {e.season_no for e in episodes}
        found: list[int] = []
        not_found: list[int] = []
        for season in self.db.children(target.id):
            number = season.season_no
            if number is None:
                continue
            provider_season = seasons.get(number)
            if number in known_seasons:
                update = ItemUpdate(metadata_at=self.now)
                if provider_season is not None:
                    update = ItemUpdate(
                        title=provider_season.title or season.title,
                        sort_title=season.sort_title,  # seasons sort by number, whatever their name
                        tvdb_id=provider_season.tvdb_id,
                        metadata_at=self.now,
                    )
                self.db.update_item(season.id, update, now=self.now)
                found.append(season.id)
            else:
                not_found.append(season.id)
            for episode in self.db.children(season.id):
                provider_episode = by_number.get((number, episode.episode_no or 0))
                if provider_episode is None:
                    if episode.metadata_at is not None:  # filled from another provider record before
                        _reset_episode(self.db, episode, self.paths)
                    not_found.append(episode.id)
                    continue
                self.db.update_item(
                    episode.id,
                    ItemUpdate(
                        title=provider_episode.title or episode.title,
                        sort_title=episode.sort_title,
                        overview=provider_episode.overview,
                        air_date=provider_episode.air_date,
                        runtime_s=provider_episode.runtime_s,
                        tvdb_id=provider_episode.tvdb_id,
                        metadata_at=self.now,
                    ),
                    now=self.now,
                )
                found.append(episode.id)
        self.db.set_metadata_attempted(found, None)
        self.db.set_metadata_attempted(not_found, self.now)
        return self.series_art(
            target,
            poster_url=record.poster_url,
            backdrop_url=record.backdrop_url,
            season_urls={n: s.poster_url for n, s in seasons.items()},
            still_urls={k: e.still_url for k, e in by_number.items()},
        )

    def series_art(
        self,
        series: Item,
        *,
        poster_url: str | None = None,
        backdrop_url: str | None = None,
        season_urls: dict[int, str | None] | None = None,
        still_urls: dict[tuple[int, int], str | None] | None = None,
    ) -> list[_ArtJob]:
        season_urls = season_urls or {}
        still_urls = still_urls or {}
        local = nfo.LocalArt()
        found = self.paths.first_episode(series, connected_only=True)
        if found is not None and (series_dir := series_folder(*found)) is not None:
            local = nfo.find_local_art(series_dir, "series")
        jobs = _job(series.id, "poster", local.poster, poster_url) + _job(
            series.id, "backdrop", local.fanart, backdrop_url
        )
        checked = [series.id]
        for season in self.db.children(series.id):
            number = season.season_no if season.season_no is not None else -1
            jobs += _job(season.id, "poster", local.season_posters.get(number), season_urls.get(number))
            checked.append(season.id)
            for episode in self.db.children(season.id):
                thumb = None
                media = self.paths.first(episode.id, connected_only=True)
                if media is not None:
                    thumb = nfo.find_local_art(media[0], "episode").thumb
                jobs += _job(episode.id, "still", thumb, still_urls.get((number, episode.episode_no or 0)))
                checked.append(episode.id)
        self.db.set_art_checked(checked, self.now)
        return jobs

    # -- shared -----------------------------------------------------------------

    def _nfo(self, item: Item) -> nfo.NfoData:
        """Text from the item's own `.nfo` (only `nfo` items), which wins over provider text."""
        if item.match_state is not MatchState.NFO:
            return nfo.NfoData()
        if item.kind is ItemKind.MOVIE:
            for file, _root in self.paths.of(item.id, connected_only=True):
                path = nfo.find_movie_nfo(file)
                data = nfo.read_movie_nfo(path) if path is not None else None
                if data is not None:
                    return data
            return nfo.NfoData()
        found = self.paths.first_episode(item, connected_only=True)
        path = nfo.find_tvshow_nfo(*found) if found is not None else None
        return (nfo.read_tvshow_nfo(path) if path is not None else None) or nfo.NfoData()

    def enrich(self, item: Item) -> list[_ArtJob]:
        """Provider pass for one pending movie or series; local art only when its provider is unusable."""
        provider = _PROVIDER_OF[item.kind]
        client = self.tmdb if item.kind is ItemKind.MOVIE else self.tvdb
        if client is None:
            return self.local_art(item)
        try:
            if isinstance(client, TmdbClient):
                movie = self.lookup_movie(client, item)
                if movie is not None:
                    jobs = self.apply_movie(item, movie)
                    self.tally.matched += 1
                    return jobs
            else:
                series = self.lookup_series(client, item)
                if series is not None:
                    episodes = client.episodes(series.tvdb_id)
                    jobs = self.apply_series(item, series, episodes)
                    self.tally.matched += 1
                    return jobs
        except ProviderAuthError as exc:
            log.warning("library metadata: %s rejected the key, disabled for this run: %s", provider, exc)
            self.tally.disable(provider, "key rejected, check the API key (and the TVDB PIN)")
            if item.kind is ItemKind.MOVIE:
                self.tmdb = None
            else:
                self.tvdb = None
            self.tally.failed += 1
            return []
        except ProviderError as exc:
            log.info("library metadata: %s lookup failed for item %d, retry next run: %s", provider, item.id, exc)
            self.tally.failed += 1
            return []
        self.db.set_metadata_attempted([item.id], self.now)
        self.tally.unmatched += 1
        return self.local_art(item)

    def local_art(self, item: Item) -> list[_ArtJob]:
        return self.movie_art(item) if item.kind is ItemKind.MOVIE else self.series_art(item)


# -- resetting -------------------------------------------------------------------


def _reset_episode(db: LibraryDB, episode: Item, paths: _Paths) -> None:
    """Back to what a scan gives an episode: its parsed title and no provider metadata."""
    title = f"Episode {episode.episode_no}"
    found = paths.first(episode.id, connected_only=False)
    if found is not None:
        parsed = parse_episode(found[0], found[1])
        if parsed is not None and parsed.episode_title:
            title = parsed.episode_title
    db.update_item(
        episode.id,
        ItemUpdate(
            title=title,
            sort_title=episode.sort_title,
            overview=None,
            air_date=None,
            runtime_s=None,
            tvdb_id=None,
            still=None,
            metadata_at=None,
        ),
    )


# -- public API ------------------------------------------------------------------


def enrich_pending(
    db: LibraryDB, settings: LibrarySettings, *, progress: Progress | None = None, limit: int | None = None
) -> EnrichReport:
    """Match pending movies and series, fill metadata and credits, then fetch artwork.

    `limit` caps the movies and series visited (movies first). Never raises for
    provider trouble; see the module docstring for the rules.
    """
    started = time.monotonic()
    now = time.time()
    tally = _Tally()
    http = _http_client()
    try:
        tmdb_client = _usable(_tmdb_client(settings, http), "tmdb", tmdb.is_online, tally)
        tvdb_client = _usable(_tvdb_client(settings, http), "tvdb", tvdb.is_online, tally)
        enricher = _Enricher(db, tmdb_client=tmdb_client, tvdb_client=tvdb_client, tally=tally, now=now)
        work: list[Item] = []
        for kind, client in ((ItemKind.MOVIE, tmdb_client), (ItemKind.SERIES, tvdb_client)):
            remaining = None if limit is None else max(limit - len(work), 0)
            if remaining == 0:
                break
            if client is not None:
                work += db.metadata_pending(kind, retry_before=now - RETRY_UNMATCHED_S, limit=remaining)
            else:
                work += db.artwork_pending(kind, limit=remaining)
        jobs: list[_ArtJob] = []
        _report(progress, "matching", 0, len(work))
        for done, pending in enumerate(work, 1):
            item = db.get_item(pending.id)  # an earlier match in this run may have merged it away
            if item is not None:
                jobs += enricher.enrich(item)
            _report(progress, "matching", done, len(work))
        _run_artwork(db, jobs, artwork_dir(settings), http, tally, progress)
    finally:
        http.close()
    report = EnrichReport(**tally.model_dump(), duration_s=round(time.monotonic() - started, 3))
    log.info(
        "library metadata: %d matched, %d unmatched, %d failed, %d artwork (%d failed)%s",
        report.matched,
        report.unmatched,
        report.failed,
        report.artwork,
        report.artwork_failed,
        "".join(f"; {m}" for m in report.messages),
    )
    return report


def _usable[C: (TmdbClient, TvdbClient)](
    client: C | None, provider: ProviderName, online: Callable[[], bool], tally: _Tally
) -> C | None:
    if client is None:
        tally.disable(provider, "no API key configured, items keep parsed titles and local art")
        return None
    if not online():
        tally.disable(provider, "offline, retried next run")
        return None
    return client


def search_candidates(
    settings: LibrarySettings, kind: Literal["movie", "series"], query: str, year: int | None = None
) -> list[MatchCandidate]:
    """Provider search for the fix-match dialog: TMDB for movies, TVDB for series.

    Empty without a key for that provider or with a blank query. Provider
    failures raise `ProviderError` (`ProviderAuthError` for a rejected key) so
    the caller can tell "nothing found" from "provider unreachable".
    """
    if not query.strip():
        return []
    http = _http_client()
    try:
        if kind == "movie":
            movies = _tmdb_client(settings, http)
            return movies.search_movie(query.strip(), year) if movies is not None else []
        shows = _tvdb_client(settings, http)
        return shows.search_series(query.strip(), year) if shows is not None else []
    finally:
        http.close()


def apply_match(
    db: LibraryDB, settings: LibrarySettings, item_id: int, provider: Literal["tmdb", "tvdb"], provider_id: int
) -> Item:
    """Pin a movie (TMDB) or series (TVDB) to `provider_id` as a `manual` match and fetch its metadata.

    When another item already has that id, this item is merged into it and the
    survivor is returned. Raises `MatchError` for an unknown item, a season or
    episode, the wrong provider for the kind, or an id the provider does not
    know. When the provider cannot be asked (no key, offline, key rejected) the
    match is still pinned and `enrich_pending` fills the metadata later.
    """
    item = db.get_item(item_id)
    if item is None:
        raise MatchError(f"no item {item_id}")
    expected = _PROVIDER_OF.get(item.kind)
    if expected is None:
        raise MatchError(f"a {item.kind.value} cannot be matched, match its series")
    if provider != expected:
        raise MatchError(f"a {item.kind.value} is matched on {expected}, not {provider}")
    http = _http_client()
    try:
        tally = _Tally()
        enricher = _Enricher(
            db,
            tmdb_client=_tmdb_client(settings, http),
            tvdb_client=_tvdb_client(settings, http),
            tally=tally,
            now=time.time(),
        )
        movie: ProviderMovie | None = None
        series: ProviderSeries | None = None
        episodes: list[ProviderEpisode] = []
        try:
            if item.kind is ItemKind.MOVIE and enricher.tmdb is not None:
                movie = enricher.tmdb.movie(provider_id)
                if movie is None:
                    raise MatchError(f"tmdb has no movie {provider_id}")
            elif item.kind is ItemKind.SERIES and enricher.tvdb is not None:
                series = enricher.tvdb.series(provider_id)
                if series is None:
                    raise MatchError(f"tvdb has no series {provider_id}")
                episodes = enricher.tvdb.episodes(provider_id)
        except ProviderError as exc:
            log.warning(
                "library metadata: %s unavailable, pinning %s %d without metadata: %s",
                provider,
                item.kind.value,
                provider_id,
                exc,
            )
            movie, series = None, None
        target = enricher.settle(item, provider_id)
        target = db.update_item(target.id, ItemUpdate(match_state=MatchState.MANUAL))
        jobs: list[_ArtJob] = []
        if movie is not None:
            jobs = enricher.apply_movie(target, movie)
        elif series is not None:
            jobs = enricher.apply_series(target, series, episodes)
        else:
            db.update_item(target.id, ItemUpdate(metadata_at=None))
            db.set_metadata_attempted([target.id], None)
        _run_artwork(db, jobs, artwork_dir(settings), http, tally, None)
    finally:
        http.close()
    result = db.get_item(target.id)
    assert result is not None
    return result


def clear_match(db: LibraryDB, item_id: int, *, now: float | None = None) -> Item:
    """Back to `unmatched`: parsed title, year and fallback key, no provider ids, metadata, credits or artwork.

    Seasons and episodes of a series go back to their scanned names. The item's
    `metadata_attempted_at` is stamped `now`, as if a lookup had found nothing:
    `enrich_pending` does not search it again (and re-accept the same wrong hit)
    until `RETRY_UNMATCHED_S` has passed; a manual match pins it at any time.
    Local art is looked for again. Raises `MatchError` for an unknown item or a
    season or episode.
    """
    item = db.get_item(item_id)
    if item is None:
        raise MatchError(f"no item {item_id}")
    if item.kind not in _PROVIDER_OF:
        raise MatchError(f"a {item.kind.value} has no match of its own, clear its series")
    paths = _Paths(db)
    title, year, key = item.title, item.year, item.fallback_key
    if item.kind is ItemKind.MOVIE:
        found = paths.first(item.id, connected_only=False)
        if found is not None:
            parsed = parse_movie(found[0], found[1])
            title, year, key = parsed.title, parsed.year, parsed.fallback_key()
    else:
        found = paths.first_episode(item, connected_only=False)
        parsed_episode = parse_episode(found[0], found[1]) if found is not None else None
        if parsed_episode is not None:
            title, year, key = parsed_episode.series_title, parsed_episode.year, parsed_episode.series_key()
    holder = db.find_item(item.kind, fallback_key=key) if key is not None else None
    if holder is not None and holder.id != item.id:
        log.info("library metadata: fallback key %s belongs to item %d, item %d keeps its own", key, holder.id, item.id)
        key = item.fallback_key
    touched = [item.id]
    db.replace_credits(item.id, [])
    db.update_item(
        item.id,
        ItemUpdate(
            title=title,
            original_title=None,
            year=year,
            overview=None,
            tmdb_id=None,
            tvdb_id=None,
            imdb_id=None,
            air_date=None,
            runtime_s=None,
            genres=[],
            rating=None,
            poster=None,
            backdrop=None,
            still=None,
            match_state=MatchState.UNMATCHED,
            fallback_key=key,
            metadata_at=None,
        ),
    )
    for season in db.children(item.id):
        number = season.season_no or 0
        db.update_item(
            season.id,
            ItemUpdate(
                title="Specials" if number == 0 else f"Season {number}",
                sort_title=season.sort_title,
                overview=None,
                tvdb_id=None,
                poster=None,
                metadata_at=None,
            ),
        )
        touched.append(season.id)
        for episode in db.children(season.id):
            _reset_episode(db, episode, paths)
            touched.append(episode.id)
    db.set_metadata_attempted(touched, None)
    db.set_metadata_attempted([item.id], time.time() if now is None else now)
    db.set_art_checked(touched, None)
    result = db.get_item(item.id)
    assert result is not None
    return result
