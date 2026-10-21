"""Incremental scan of the configured library folders into `library.db`.

One pass over a folder:

1. Online check (`folder_is_online`). An offline folder is not walked: its
   sources become `offline` and its items stay as they are.
2. Stat walk with the shared skip rules (`maneki.library.skips_dir`, hidden
   files and folders), the video extensions of the folder browser, and
   extras (`parse.is_extra`) left out.
3. Change detection on (size, mtime) against the folder's source rows. An
   unchanged file is only stamped as seen: no hashing, no ffprobe.
4. A new or changed file is fingerprinted. A new path whose fingerprint
   matches a `missing` or `offline` source, or a `connected` one whose file
   is gone, re-attaches that source (moved, renamed, remounted): the source
   id and its item links stay. Anything else is ffprobed and inserted.
5. Item resolution for sources without items: movie folders through
   `parse_movie` and the movie `.nfo`, series folders through `parse_episode`,
   `tvshow.nfo` and the episode `.nfo` (one link per episode of a
   multi-episode file). An `.nfo` provider id pins the item (`match_state = nfo`).
   A source still linked to items of the other kind (the folder changed type)
   is unlinked, the items left empty are deleted, and it is resolved again.
6. Sources of the folder not seen in this pass become `missing`.

Hashing and ffprobe run in a small thread pool outside any transaction; the
DB writes of each batch then commit in one short transaction, so API reads
on the shared connection never wait for a whole scan. A file that vanishes
or cannot be read mid-scan is an `errors` entry, never an exception.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from itertools import batched
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from maneki.ffmpeg import ffprobe_path
from maneki.library import skips_dir
from maneki.video.inspect import probe_video_file
from maneki.video.library.config import LibrarySettings
from maneki.video.library.db import LibraryDB, LibraryDBError
from maneki.video.library.fingerprint import fingerprint
from maneki.video.library.models import (
    FolderType,
    Item,
    ItemKind,
    ItemUpdate,
    LibraryFolder,
    MatchState,
    Progress,
    Source,
    SourceProbe,
    SourceState,
)
from maneki.video.library.nfo import (
    NfoData,
    find_episode_nfo,
    find_movie_nfo,
    find_tvshow_nfo,
    read_episode_nfos,
    read_movie_nfo,
    read_tvshow_nfo,
)
from maneki.video.library.parse import ParsedEpisode, is_extra, parse_episode, parse_movie
from maneki.video.serve.scan import VIDEO_EXTENSIONS
from maneki.video.serve.subtitles import TEXT_SUBTITLE_CODECS, discover_sidecars

log = logging.getLogger(__name__)


# Mount root checked for removable volumes: a folder under `/Volumes/<name>`
# is only online while `/Volumes/<name>` is a mount point, so the empty
# directory an unmounted volume can leave behind reads as offline.
VOLUMES_DIR = Path("/Volumes")

# Files per DB transaction. Small enough that a batch commits in milliseconds.
BATCH_SIZE = 64

# Concurrent fingerprint reads and ffprobes, as in the folder browser's prewarm.
PROBE_CONCURRENCY = 8

# Video streams that are cover art, not the picture (`attached_pic` in mkv/mp4).
_COVER_CODECS = frozenset({"mjpeg", "png", "bmp", "gif", "webp"})

# Episodes numbered without a season (`Show - 1071.mkv`) go to this season.
ABSOLUTE_SEASON = 1


class ScanReport(BaseModel):
    """What one folder scan did."""

    model_config = ConfigDict(frozen=True)

    folder_id: int
    online: bool
    added: int = 0
    changed: int = 0
    reattached: int = 0
    missing: int = 0
    unchanged: int = 0
    relinked: int = 0  # sources moved to items of the folder's new type
    errors: list[str] = Field(default_factory=list)
    duration_s: float = 0.0


class _DiskFile(BaseModel):
    """One video file found by the walk."""

    model_config = ConfigDict(frozen=True)

    rel_path: str
    path: Path
    size: int
    mtime: float


class _Work(BaseModel):
    """A new or changed file on its way through hashing and probing."""

    file: _DiskFile
    existing: Source | None = None  # the row at the same path, if any
    fingerprint: str | None = None
    reattach: Source | None = None  # a known source this file is (moved/remounted)
    probe: SourceProbe | None = None


# -- folders --------------------------------------------------------------


def folder_is_online(path: Path) -> bool:
    """The folder exists and is a directory; under `/Volumes/<name>` the volume must also be mounted."""
    try:
        if not path.is_dir():
            return False
    except OSError:
        return False
    try:
        rel = path.relative_to(VOLUMES_DIR)
    except ValueError:
        return True
    if not rel.parts:
        return True
    volume = VOLUMES_DIR / rel.parts[0]
    # macOS links the boot volume into /Volumes (`Macintosh HD -> /`): a symlink is never a mount point.
    return os.path.ismount(volume) or volume.is_symlink()


def sync_folders(db: LibraryDB, settings: LibrarySettings) -> list[LibraryFolder]:
    """Upsert every configured folder; folders only in the DB are left alone. Returns every DB folder."""
    for configured in settings.folders:
        known = db.get_folder_by_path(configured.path)
        if known is None or known.type is not configured.type:
            db.upsert_folder(configured.path, configured.type)
    return db.list_folders()


def _set_offline(db: LibraryDB, folder: LibraryFolder) -> None:
    if folder.online:
        db.set_folder_online(folder.id, False)
    db.set_folder_sources_state(folder.id, SourceState.OFFLINE)


def check_folders_online(db: LibraryDB) -> list[LibraryFolder]:
    """Re-evaluate `online` for every folder (stat calls only); returns the folders whose state flipped.

    An offline folder's sources become `offline`. A folder coming back keeps
    its sources as they are until the next scan reconnects them.
    """
    flipped: list[LibraryFolder] = []
    for folder in db.list_folders():
        online = folder_is_online(Path(folder.path))
        if online:
            if not folder.online:
                db.set_folder_online(folder.id, True)
        else:
            _set_offline(db, folder)
        if online != folder.online:
            fresh = db.get_folder(folder.id)
            if fresh is not None:
                flipped.append(fresh)
    return flipped


def scan_all(
    db: LibraryDB, settings: LibrarySettings, *, full: bool = False, progress: Progress | None = None
) -> list[ScanReport]:
    """`sync_folders`, `check_folders_online`, then `scan_folder` for each configured folder.

    Offline folders are not walked; their report says `online=False`.
    """
    sync_folders(db, settings)
    check_folders_online(db)
    reports: list[ScanReport] = []
    for configured in settings.folders:
        folder = db.get_folder_by_path(configured.path)
        if folder is not None:
            reports.append(scan_folder(db, folder, full=full, progress=progress))
    return reports


# -- probing --------------------------------------------------------------


def probe_source(path: Path) -> SourceProbe | None:
    """Probe one file with ffprobe into the source's probe fields; None when ffprobe cannot read it.

    One ffprobe call through the inspector (`probe_video_file`) for duration,
    picture size, codecs, bitrate and text subtitle streams, plus the subtitle
    sidecars the folder browser lists (`discover_sidecars`).
    """
    probed = probe_video_file(path)
    if probed is None:
        return None
    pictures = [v for v in probed.video if v.codec.lower() not in _COVER_CODECS] or probed.video
    video = pictures[0] if pictures else None
    subtitles: list[dict[str, object]] = []
    for sidecar in discover_sidecars(path):
        subtitles.append({"lang": sidecar.language, "format": sidecar.fmt, "embedded": False})
    for stream in probed.subtitles:
        if stream.codec.lower() in TEXT_SUBTITLE_CODECS:
            subtitles.append(
                {"lang": stream.language or "und", "format": stream.codec, "embedded": True, "title": stream.title}
            )
    return SourceProbe(
        duration_s=probed.format.duration_s,
        width=video.width or None if video else None,
        height=video.height or None if video else None,
        video_codec=video.codec if video else None,
        audio_codecs=[a.codec for a in probed.audio],
        bitrate=probed.format.bitrate_bps,
        subtitles=subtitles,
    )


def _probe_of(source: Source) -> SourceProbe:
    """The probe fields a source already holds."""
    return SourceProbe(
        duration_s=source.duration_s,
        width=source.width,
        height=source.height,
        video_codec=source.video_codec,
        audio_codecs=source.audio_codecs,
        bitrate=source.bitrate,
        subtitles=source.subtitles,
    )


# -- walking --------------------------------------------------------------


def _walk(root: Path, errors: list[str], progress: Progress | None) -> tuple[list[_DiskFile], bool]:
    """Every video file under `root` with its size and mtime; False when `root` itself cannot be listed."""
    found: list[_DiskFile] = []
    visited: set[tuple[int, int]] = set()
    stack = [root]
    root_ok = True
    while stack:
        current = stack.pop()
        try:
            st = current.stat()
            if (st.st_dev, st.st_ino) in visited:
                continue  # symlink loop
            visited.add((st.st_dev, st.st_ino))
            with os.scandir(current) as it:
                entries = list(it)
        except OSError as exc:
            if current == root:
                root_ok = False
            errors.append(f"cannot list {_rel(current, root) or '.'}: {exc.strerror or exc}")
            continue
        for entry in entries:
            if entry.name.startswith("."):
                continue  # dotfiles, AppleDouble stubs, .Trashes, .maneki
            child = Path(entry.path)
            try:
                if entry.is_dir():
                    if not skips_dir(child, at_root=False):
                        stack.append(child)
                    continue
                if not entry.is_file() or child.suffix.lower() not in VIDEO_EXTENSIONS:
                    continue
                if is_extra(child, root):
                    continue
                st = entry.stat()
            except OSError as exc:
                errors.append(f"cannot read {_rel(child, root)}: {exc.strerror or exc}")
                continue
            found.append(_DiskFile(rel_path=_rel(child, root), path=child, size=st.st_size, mtime=st.st_mtime))
            if progress is not None:
                progress("walking", len(found), 0)
    found.sort(key=lambda f: f.rel_path)
    return found, root_ok


def _rel(path: Path, root: Path) -> str:
    rel = path.relative_to(root).as_posix()
    return "" if rel == "." else rel


# -- scanning -------------------------------------------------------------


class _Scan:
    """State of one `scan_folder` call."""

    def __init__(self, db: LibraryDB, folder: LibraryFolder, *, full: bool, progress: Progress | None) -> None:
        self.db = db
        self.folder = folder
        self.root = Path(folder.path)
        self.full = full
        self.progress = progress
        self.errors: list[str] = []
        self.added = 0
        self.changed = 0
        self.reattached = 0
        self.unchanged = 0
        self.relinked = 0
        self.done = 0
        self.total = 0
        self.claimed: set[int] = set()  # sources re-attached in this pass
        self.folder_paths: dict[int, Path] = {}
        self.has_ffprobe = ffprobe_path() is not None

    def tick(self) -> None:
        self.done += 1
        if self.progress is not None:
            self.progress("probing", self.done, self.total)

    def guarded(self, rel_path: str, step: Callable[[], object]) -> bool:
        """Run one file's writes in a savepoint of the batch; a failure is an error entry and leaves nothing."""
        try:
            with self.db.savepoint("scan_file"):
                step()
        except (sqlite3.Error, OSError, ValueError, LibraryDBError) as exc:
            self.errors.append(f"{rel_path}: {exc}")
            return False
        return True

    def link_items(self, file: _DiskFile, source: Source) -> None:
        """Resolve items for a source that has none yet (its own savepoint: the source row stays either way).

        A source linked to items of the other kind (its folder changed type from
        movies to series or back) is unlinked first, the items left without any
        source are deleted, and the source is resolved again for this folder.
        """
        linked = self.db.source_items(source.id)
        fits = ItemKind.MOVIE if self.folder.type is FolderType.MOVIES else ItemKind.EPISODE
        misfits = [item.id for item in linked if item.kind is not fits]
        if misfits:
            self.guarded(file.rel_path, lambda: self._unlink(source, misfits))
        if len(misfits) == len(linked):
            self.guarded(file.rel_path, lambda: self.resolve(file, source))

    def _unlink(self, source: Source, item_ids: list[int]) -> None:
        for item_id in item_ids:
            self.db.unlink_source(item_id, source.id)
        self.db.delete_sourceless_items(item_ids)
        self.relinked += 1

    # unchanged files ------------------------------------------------------

    def keep(self, batch: Sequence[tuple[_DiskFile, Source]]) -> None:
        with self.db.transaction():
            self.db.mark_sources_seen([src.id for _, src in batch])
            for file, src in batch:
                self.link_items(file, src)
        for _ in batch:
            self.unchanged += 1
            self.tick()

    # new and changed files ------------------------------------------------

    def process(self, batch: Sequence[_Work], pool: ThreadPoolExecutor) -> None:
        for work, result in zip(batch, pool.map(self._hash, batch), strict=True):
            if isinstance(result, str):
                work.fingerprint = result
            else:
                self.errors.append(f"cannot read {work.file.rel_path}: {result.strerror or result}")
        hashed = [w for w in batch if w.fingerprint is not None]
        for work in hashed:
            if work.existing is None:
                work.reattach = self._reattach_candidate(work)
            elif not self.full and work.fingerprint == work.existing.fingerprint:
                work.probe = _probe_of(work.existing)  # touched, not rewritten
        to_probe = [w for w in hashed if w.reattach is None and w.probe is None]
        for work, probe in zip(to_probe, pool.map(self._probe, to_probe), strict=True):
            if probe is None and self.has_ffprobe:
                self.errors.append(f"ffprobe could not read {work.file.rel_path}; indexed without stream info")
            work.probe = probe or SourceProbe()
        with self.db.transaction():
            for work in hashed:
                self._apply(work)
        for _ in batch:
            self.tick()

    def _hash(self, work: _Work) -> str | OSError:
        try:
            return fingerprint(work.file.path, work.file.size)
        except OSError as exc:
            return exc

    def _probe(self, work: _Work) -> SourceProbe | None:
        try:
            return probe_source(work.file.path)
        except OSError:
            return None

    def _folder_path(self, folder_id: int) -> Path | None:
        if folder_id not in self.folder_paths:
            folder = self.db.get_folder(folder_id)
            if folder is None:
                return None
            self.folder_paths[folder_id] = Path(folder.path)
        return self.folder_paths[folder_id]

    def _reattach_candidate(self, work: _Work) -> Source | None:
        """A known source this new path is: missing or offline, or connected but gone from its old path."""
        assert work.fingerprint is not None
        candidates = [s for s in self.db.find_sources_by_fingerprint(work.fingerprint) if s.id not in self.claimed]
        for state in (SourceState.MISSING, SourceState.OFFLINE):
            for source in candidates:
                if source.state is state:
                    self.claimed.add(source.id)
                    return source
        for source in candidates:
            base = self._folder_path(source.folder_id)
            if base is not None and not (base / source.rel_path).exists():
                self.claimed.add(source.id)
                return source
        return None

    def _apply(self, work: _Work) -> None:
        file = work.file
        fp = work.fingerprint
        assert fp is not None
        written: list[Source] = []

        def write() -> None:
            if work.reattach is not None:
                written.append(
                    self.db.reattach_source(
                        work.reattach.id,
                        folder_id=self.folder.id,
                        rel_path=file.rel_path,
                        size=file.size,
                        mtime=file.mtime,
                    )
                )
            elif work.existing is not None:
                source = self.db.update_source_probe(
                    work.existing.id,
                    size=file.size,
                    mtime=file.mtime,
                    fingerprint=fp,
                    probe=work.probe or SourceProbe(),
                )
                self.db.mark_sources_seen([source.id])
                written.append(source)
            else:
                written.append(
                    self.db.insert_source(
                        self.folder.id,
                        file.rel_path,
                        size=file.size,
                        mtime=file.mtime,
                        fingerprint=fp,
                        probe=work.probe,
                    )
                )

        if not self.guarded(file.rel_path, write):
            return
        if work.reattach is not None:
            self.reattached += 1
        elif work.existing is not None:
            self.changed += 1
        else:
            self.added += 1
        self.link_items(file, written[0])

    # item resolution ------------------------------------------------------

    def resolve(self, file: _DiskFile, source: Source) -> None:
        """Link the source to its movie, or to each episode it holds."""
        if self.folder.type is FolderType.MOVIES:
            items = [self._movie(file.path)]
        else:
            parsed = parse_episode(file.path, self.root)
            if parsed is None:
                raise ValueError("no season or episode number in the file name; not indexed")
            items = self._episodes(file.path, parsed)
        for item in items:
            self.db.link_source(item.id, source.id)

    def _movie(self, path: Path) -> Item:
        parsed = parse_movie(path, self.root)
        nfo_path = find_movie_nfo(path)
        nfo = read_movie_nfo(nfo_path) if nfo_path is not None else None
        pinned = nfo is not None and (nfo.tmdb_id is not None or nfo.imdb_id is not None)
        item, created = self.db.get_or_create_movie(
            title=(nfo.title if nfo else None) or parsed.title,
            year=(nfo.year if nfo else None) or parsed.year,
            tmdb_id=nfo.tmdb_id if nfo else None,
            imdb_id=nfo.imdb_id if nfo else None,
            fallback_key=parsed.fallback_key(),
            match_state=MatchState.NFO if pinned else MatchState.UNMATCHED,
        )
        return self._apply_nfo(item, nfo, created=created, pinned=pinned)

    def _series(self, path: Path, parsed: ParsedEpisode) -> Item:
        nfo_path = find_tvshow_nfo(path, self.root)
        nfo = read_tvshow_nfo(nfo_path) if nfo_path is not None else None
        pinned = nfo is not None and (nfo.tvdb_id is not None or nfo.imdb_id is not None)
        item, created = self.db.get_or_create_series(
            title=(nfo.title if nfo else None) or parsed.series_title,
            year=(nfo.year if nfo else None) or parsed.year,
            tvdb_id=nfo.tvdb_id if nfo else None,
            imdb_id=nfo.imdb_id if nfo else None,
            fallback_key=parsed.series_key(),
            match_state=MatchState.NFO if pinned else MatchState.UNMATCHED,
        )
        return self._apply_nfo(item, nfo, created=created, pinned=pinned)

    def _apply_nfo(self, item: Item, nfo: NfoData | None, *, created: bool, pinned: bool) -> Item:
        """Fill an item from its `.nfo`: on creation, or when the `.nfo` pins an item still unmatched."""
        if nfo is None:
            return item
        update: dict[str, object] = {}
        if not created:
            if not pinned or item.match_state is not MatchState.UNMATCHED:
                return item
            update["match_state"] = MatchState.NFO
            if nfo.title:
                update["title"] = nfo.title
            if nfo.year:
                update["year"] = nfo.year
            if item.kind is ItemKind.MOVIE and nfo.tmdb_id is not None and item.tmdb_id is None:
                update["tmdb_id"] = nfo.tmdb_id
            if item.kind is ItemKind.SERIES and nfo.tvdb_id is not None and item.tvdb_id is None:
                update["tvdb_id"] = nfo.tvdb_id
            if nfo.imdb_id and not item.imdb_id:
                update["imdb_id"] = nfo.imdb_id
        update.update(_nfo_fields(nfo))
        if not update:
            return item
        return self.db.update_item(item.id, ItemUpdate.model_validate(update))

    def _episodes(self, path: Path, parsed: ParsedEpisode) -> list[Item]:
        series = self._series(path, parsed)
        season_no = parsed.season if parsed.season is not None else ABSOLUTE_SEASON
        season, _ = self.db.get_or_create_season(series.id, season_no)
        nfo_path = find_episode_nfo(path)
        by_number = {n.episode: n for n in (read_episode_nfos(nfo_path) if nfo_path is not None else [])}
        episodes: list[Item] = []
        for number, key in zip(parsed.episodes, parsed.episode_keys(), strict=True):
            nfo = by_number.get(number)
            keyed = self.db.find_item(ItemKind.EPISODE, fallback_key=key)
            if keyed is not None and keyed.parent_id != season.id:
                key_or_none = None  # the key belongs to an episode of another series
            else:
                key_or_none = key
            episode, created = self.db.get_or_create_episode(
                season.id,
                number,
                title=(nfo.title if nfo else None) or parsed.episode_title,
                fallback_key=key_or_none,
            )
            if created and nfo is not None:
                fields = _nfo_fields(nfo)
                if nfo.tvdb_id is not None:
                    fields["tvdb_id"] = nfo.tvdb_id
                if fields:
                    episode = self.db.update_item(episode.id, ItemUpdate.model_validate(fields))
            episodes.append(episode)
        return episodes


def _nfo_fields(nfo: NfoData) -> dict[str, object]:
    """Descriptive fields an `.nfo` carries (titles and ids are handled by the caller)."""
    fields: dict[str, object] = {}
    if nfo.original_title:
        fields["original_title"] = nfo.original_title
    if nfo.plot:
        fields["overview"] = nfo.plot
    if nfo.genres:
        fields["genres"] = nfo.genres
    if nfo.rating is not None:
        fields["rating"] = nfo.rating
    if nfo.imdb_id:
        fields["imdb_id"] = nfo.imdb_id
    return fields


def scan_folder(
    db: LibraryDB, folder: LibraryFolder, *, full: bool = False, progress: Progress | None = None
) -> ScanReport:
    """Scan one folder incrementally (see the module docstring); `full` re-hashes and re-probes every file."""
    started = time.monotonic()
    seen_since = time.time()
    root = Path(folder.path)
    if not folder_is_online(root):
        _set_offline(db, folder)
        return ScanReport(folder_id=folder.id, online=False, duration_s=time.monotonic() - started)
    if not folder.online:
        db.set_folder_online(folder.id, True)

    scan = _Scan(db, folder, full=full, progress=progress)
    files, root_ok = _walk(root, scan.errors, progress)
    scan.total = len(files)

    existing = {s.rel_path: s for s in db.folder_sources(folder.id)}
    unchanged: list[tuple[_DiskFile, Source]] = []
    work: list[_Work] = []
    for file in files:
        src = existing.get(file.rel_path)
        if src is not None and not full and src.size == file.size and src.mtime == file.mtime:
            unchanged.append((file, src))
        elif src is None and folder.type is FolderType.SERIES and parse_episode(file.path, root) is None:
            scan.errors.append(f"{file.rel_path}: no season or episode number in the file name; not indexed")
            scan.tick()
        else:
            work.append(_Work(file=file, existing=src))

    for batch in batched(unchanged, BATCH_SIZE):
        scan.keep(batch)
    if work and not scan.has_ffprobe:
        scan.errors.append(
            "ffprobe not found (install ffmpeg or set MANEKI_FFPROBE): files indexed without stream info"
        )
    if work:
        with ThreadPoolExecutor(max_workers=PROBE_CONCURRENCY, thread_name_prefix="library-scan") as pool:
            for chunk in batched(work, BATCH_SIZE):
                scan.process(chunk, pool)

    missing = 0
    if root_ok and folder_is_online(root):
        missing = db.mark_unseen_missing(folder.id, seen_since=seen_since)
        db.set_folder_scanned(folder.id)
    else:
        scan.errors.append("folder could not be listed or went offline during the scan; nothing marked missing")
    report = ScanReport(
        folder_id=folder.id,
        online=True,
        added=scan.added,
        changed=scan.changed,
        reattached=scan.reattached,
        missing=missing,
        unchanged=scan.unchanged,
        relinked=scan.relinked,
        errors=scan.errors,
        duration_s=time.monotonic() - started,
    )
    log.info(
        "library scan %s: %d added, %d changed, %d reattached, %d missing, %d unchanged, %d relinked, %d errors"
        " (%.1fs)",
        folder.path,
        report.added,
        report.changed,
        report.reattached,
        report.missing,
        report.unchanged,
        report.relinked,
        len(report.errors),
        report.duration_s,
    )
    return report
