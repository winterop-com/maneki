"""The library's background indexing while `maneki serve` runs.

One `LibraryJob` per server:

- on start, one run of `scan_all` then `enrich_pending` in a worker thread;
- one filesystem watcher per configured online folder (the debounced
  `VideoLibraryWatcher`), whose changes queue an incremental scan of that folder;
- a mount poller (`check_folders_online` every 60 s) that flips folders whose
  volume went or came back, and queues a scan of every folder that came back;
- `request_scan(full)` for the admin Rescan button, refused while a run is going;
- `status()`, fed by the scanner's and the matcher's progress callbacks.

Runs never overlap: work is queued (one whole-library run, and a set of folders)
and drained by one runner task. A scan that raises is logged and the job stays
usable; stopping the server aborts a running scan at its next progress tick.

The scanner and matcher are resolved when first called, so the defaults stay
the real `scanner.scan_all` / `metadata.enrich_pending` while tests inject fakes.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import logging
import threading
import time
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any, Literal, Protocol, cast, get_args

from pydantic import BaseModel, ConfigDict
from watchdog.events import (
    DirCreatedEvent,
    DirDeletedEvent,
    DirMovedEvent,
    FileClosedEvent,
    FileCreatedEvent,
    FileDeletedEvent,
    FileModifiedEvent,
    FileMovedEvent,
    FileSystemEvent,
)

from maneki.video.library.config import LibrarySettings
from maneki.video.library.db import LibraryDB
from maneki.video.library.models import LibraryFolder
from maneki.video.serve.watcher import DEFAULT_DEBOUNCE_S, VideoLibraryWatcher

log = logging.getLogger(__name__)

# Events that can change what a folder holds. Reads (`opened`, `closed_no_write`), which
# every HLS segment transcode of a library file causes, must not queue a rescan.
_CHANGE_EVENTS: list[type[FileSystemEvent]] = [
    FileCreatedEvent,
    FileDeletedEvent,
    FileModifiedEvent,
    FileMovedEvent,
    FileClosedEvent,
    DirCreatedEvent,
    DirDeletedEvent,
    DirMovedEvent,
]

ScanPhase = Literal["idle", "walking", "probing", "matching", "artwork"]
_PHASES: frozenset[str] = frozenset(get_args(ScanPhase))

# (phase, done, total), called by the scanner and the matcher as they go.
type Progress = Callable[[str, int, int], None]

DEFAULT_POLL_INTERVAL_S = 60.0
# How long server shutdown waits for a running scan to notice it should stop.
_STOP_WAIT_S = 10.0


class ScanAll(Protocol):
    """`scanner.scan_all`."""

    def __call__(
        self, db: LibraryDB, settings: LibrarySettings, /, *, full: bool = False, progress: Progress | None = None
    ) -> object: ...


class ScanFolder(Protocol):
    """`scanner.scan_folder`."""

    def __call__(
        self, db: LibraryDB, folder: LibraryFolder, /, *, full: bool = False, progress: Progress | None = None
    ) -> object: ...


class Enrich(Protocol):
    """`metadata.enrich_pending`."""

    def __call__(self, db: LibraryDB, settings: LibrarySettings, /, *, progress: Progress | None = None) -> object: ...


class CheckOnline(Protocol):
    """`scanner.check_folders_online`: the folders whose online state flipped."""

    def __call__(self, db: LibraryDB, /) -> list[LibraryFolder]: ...


class ScanStatus(BaseModel):
    """What the indexing job is doing (`GET /video/api/library/status`)."""

    model_config = ConfigDict(frozen=True)

    running: bool = False
    phase: ScanPhase = "idle"
    done: int = 0
    total: int = 0
    started_at: float | None = None
    finished_at: float | None = None


class _Stopping(BaseException):
    """Raised out of a progress callback to end a scan when the server stops.

    A BaseException, like `asyncio.CancelledError`, so a scanner that records
    per-file errors and carries on does not swallow it.
    """


def _wave_b(module: str, name: str) -> Any:
    """`maneki.video.library.<module>.<name>`, imported on first use."""
    return getattr(importlib.import_module(f"maneki.video.library.{module}"), name)


class LibraryJob:
    """Startup scan, folder watchers, mount poller and scan status for one server."""

    def __init__(
        self,
        db: LibraryDB,
        settings: LibrarySettings,
        *,
        scan: ScanAll | None = None,
        enrich: Enrich | None = None,
        check_online: CheckOnline | None = None,
        scan_folder: ScanFolder | None = None,
        settings_provider: Callable[[], LibrarySettings] | None = None,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        debounce_s: float = DEFAULT_DEBOUNCE_S,
    ) -> None:
        """Index `db` from the folders in `settings`.

        `scan`, `enrich`, `check_online` and `scan_folder` default to the scanner's
        and matcher's functions. `settings_provider`, when given, is read at the
        start of every run instead of `settings`, so folders added while the server
        runs are scanned.
        """
        self._db = db
        self._fixed_settings = settings
        self._settings_provider = settings_provider
        self._scan = scan
        self._enrich = enrich
        self._check_online = check_online
        self._scan_folder = scan_folder
        self._poll_interval_s = poll_interval_s
        self._debounce_s = debounce_s

        # Guards everything below; progress callbacks arrive from the worker thread.
        self._lock = threading.Lock()
        self._status = ScanStatus()
        self._active = False  # a runner owns the queue
        self._stopping = False
        self._want_all: bool | None = None  # a queued whole-library run, and its `full`
        self._pending: set[int] = set()  # folders queued for an incremental scan

        self._loop: asyncio.AbstractEventLoop | None = None
        self._runner: asyncio.Task[None] | None = None
        self._poller: asyncio.Task[None] | None = None
        self._watchers: dict[int, VideoLibraryWatcher] = {}

    # -- public -----------------------------------------------------------------

    def settings(self) -> LibrarySettings:
        """The library settings this job runs with right now."""
        return self._settings_provider() if self._settings_provider is not None else self._fixed_settings

    def status(self) -> ScanStatus:
        """The current scan state."""
        with self._lock:
            return self._status

    async def start(self) -> None:
        """Queue the startup run and start the mount poller; watchers follow the first run."""
        if self._loop is not None:
            return
        self._loop = asyncio.get_running_loop()
        with self._lock:
            self._want_all = False
            self._kick_locked()
        self._poller = self._loop.create_task(self._poll_forever())

    def request_scan(self, full: bool = False) -> bool:
        """Start a whole-library run; False while one (or a folder scan) is running. Any thread."""
        with self._lock:
            if self._stopping or self._loop is None or self._active:
                return False
            self._want_all = full
            self._kick_locked()
        return True

    async def stop(self) -> None:
        """Stop polling and watching, and let a running scan end at its next progress tick."""
        with self._lock:
            self._stopping = True
        if self._poller is not None:
            self._poller.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._poller
        watchers, self._watchers = list(self._watchers.values()), {}
        for watcher in watchers:
            await asyncio.to_thread(watcher.stop)
        runner = self._runner
        if runner is not None and not runner.done():
            _, still_running = await asyncio.wait({runner}, timeout=_STOP_WAIT_S)
            if still_running:
                log.warning("library: a scan is still running at shutdown; leaving it to finish")

    # -- queue ------------------------------------------------------------------

    def _kick_locked(self) -> None:
        """Make sure a runner drains the queue. Caller holds the lock."""
        if self._active or self._loop is None:
            return
        self._active = True
        self._status = ScanStatus(running=True, phase="walking", started_at=time.time())
        self._loop.call_soon_threadsafe(self._spawn_runner)

    def _spawn_runner(self) -> None:
        assert self._loop is not None
        self._runner = self._loop.create_task(self._run())

    def _next_locked(self) -> tuple[Literal["all"], bool] | tuple[Literal["folder"], int] | None:
        if self._stopping:
            return None
        if self._want_all is not None:
            full, self._want_all = self._want_all, None
            return ("all", full)
        if self._pending:
            return ("folder", self._pending.pop())
        return None

    async def _run(self) -> None:
        while True:
            with self._lock:
                work = self._next_locked()
                if work is None:
                    self._active = False
                    self._status = self._status.model_copy(
                        update={"running": False, "phase": "idle", "finished_at": time.time()}
                    )
                    return
            try:
                await asyncio.to_thread(self._work, work)
            except Exception:  # _work logs its own failures; this is the thread hand-off itself
                log.exception("library: background run failed")
            await self._sync_watchers()

    def _queue_folder(self, folder_id: int) -> None:
        with self._lock:
            if self._stopping:
                return
            self._pending.add(folder_id)
            self._kick_locked()

    # -- work (worker thread) ---------------------------------------------------

    def _progress(self, phase: str, done: int, total: int) -> None:
        with self._lock:
            if self._stopping:
                raise _Stopping
            if phase in _PHASES:
                self._status = self._status.model_copy(
                    update={"phase": cast(ScanPhase, phase), "done": done, "total": total}
                )

    def _work(self, work: tuple[Literal["all"], bool] | tuple[Literal["folder"], int]) -> None:
        settings = self.settings()
        try:
            if work[0] == "all":
                scan: ScanAll = self._scan or _wave_b("scanner", "scan_all")
                scan(self._db, settings, full=work[1], progress=self._progress)
            else:
                folder = self._db.get_folder(work[1])
                if folder is None or not folder.online or not _configured(settings, folder):
                    return
                scan_folder: ScanFolder = self._scan_folder or _wave_b("scanner", "scan_folder")
                scan_folder(self._db, folder, full=False, progress=self._progress)
        except _Stopping:
            return
        except Exception:
            log.exception("library: scan failed (%s)", "all folders" if work[0] == "all" else f"folder {work[1]}")
        try:
            enrich: Enrich = self._enrich or _wave_b("metadata", "enrich_pending")
            enrich(self._db, settings, progress=self._progress)
        except _Stopping:
            return
        except Exception:
            log.exception("library: metadata enrichment failed")

    # -- mount poller -----------------------------------------------------------

    async def _poll_forever(self) -> None:
        while True:
            await asyncio.sleep(self._poll_interval_s)
            await self._poll_once()

    async def _poll_once(self) -> None:
        try:
            check: CheckOnline = self._check_online or _wave_b("scanner", "check_folders_online")
            changed = await asyncio.to_thread(check, self._db)
        except Exception:
            log.exception("library: folder online check failed")
            return
        settings = self.settings()
        for folder in changed:
            if folder.online:
                log.info("library: folder %s is back online; scanning it", folder.path)
                if _configured(settings, folder):
                    self._queue_folder(folder.id)
            else:
                log.info("library: folder %s went offline; its sources are offline", folder.path)
        if changed:
            await self._sync_watchers()

    # -- watchers ---------------------------------------------------------------

    async def _sync_watchers(self) -> None:
        """One watcher per configured online folder, none for the rest."""
        if self._stopping or self._loop is None:
            return
        try:
            settings = self.settings()
            wanted = {f.id: f for f in self._db.list_folders() if f.online and _configured(settings, f)}
        except Exception:
            log.exception("library: cannot read the folder list for watching")
            return
        for folder_id in [fid for fid in self._watchers if fid not in wanted]:
            await asyncio.to_thread(self._watchers.pop(folder_id).stop)
        for folder_id, folder in wanted.items():
            if folder_id in self._watchers or self._stopping:
                continue
            watcher = VideoLibraryWatcher(
                Path(folder.path), self._on_change(folder_id), debounce_s=self._debounce_s, event_filter=_CHANGE_EVENTS
            )
            try:
                await asyncio.to_thread(watcher.start, self._loop)
            except Exception:
                # inotify watch limit, permissions, a folder that vanished just now: the poller and
                # the next run still cover it.
                log.exception("library: cannot watch %s", folder.path)
                continue
            self._watchers[folder_id] = watcher

    def _on_change(self, folder_id: int) -> Callable[[], Coroutine[object, object, None]]:
        async def changed() -> None:
            self._queue_folder(folder_id)

        return changed


def _configured(settings: LibrarySettings, folder: LibraryFolder) -> bool:
    """Whether the folder is still in `[[library.folders]]` (DB rows outlive config entries)."""
    return any(str(f.path) == folder.path for f in settings.folders)
