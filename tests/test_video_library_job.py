"""`LibraryJob`: startup run, follow-up runs while running, failure recovery, mount poller, watchers, shutdown."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from maneki.video.library.config import FolderConfig, LibrarySettings
from maneki.video.library.db import LibraryDB
from maneki.video.library.job import LibraryJob
from maneki.video.library.models import FolderType, LibraryFolder, Progress, SourceProbe, SourceState


@pytest.fixture
def db(tmp_path: Path) -> Iterator[LibraryDB]:
    lib = LibraryDB(tmp_path / "data" / "library.db")
    yield lib
    lib.close()


@pytest.fixture
def movies(tmp_path: Path) -> Path:
    path = tmp_path / "media" / "Movies"
    path.mkdir(parents=True)
    return path


@pytest.fixture
def settings(tmp_path: Path, movies: Path) -> LibrarySettings:
    return LibrarySettings(data_dir=tmp_path / "data", folders=[FolderConfig(path=movies, type=FolderType.MOVIES)])


class Fakes:
    """Scanner and matcher stand-ins that record calls and do what the real ones do to the DB."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.folder_scans: list[int] = []
        self.scan_gate: threading.Event | None = None  # set: the whole-library scan may finish
        self.scan_error: Exception | None = None

    def scan(
        self, db: LibraryDB, settings: LibrarySettings, *, full: bool = False, progress: Progress | None = None
    ) -> None:
        self.calls.append(f"scan full={full}")
        if self.scan_error is not None:
            error, self.scan_error = self.scan_error, None
            raise error
        for folder in settings.folders:
            db.set_folder_online(db.upsert_folder(folder.path, folder.type).id, folder.path.is_dir())
        if progress is not None:
            progress("walking", 1, 2)
        if self.scan_gate is not None:
            assert self.scan_gate.wait(5)
        if progress is not None:
            progress("probing", 2, 2)

    def scan_folder(
        self, db: LibraryDB, folder: LibraryFolder, *, full: bool = False, progress: Progress | None = None
    ) -> None:
        self.calls.append(f"scan_folder {folder.id}")
        self.folder_scans.append(folder.id)
        db.mark_sources_seen([s.id for s in db.folder_sources(folder.id)])

    def enrich(self, db: LibraryDB, settings: LibrarySettings, *, progress: Progress | None = None) -> None:
        self.calls.append("enrich")
        if progress is not None:
            progress("matching", 1, 1)

    @staticmethod
    def check_online(db: LibraryDB) -> list[LibraryFolder]:
        changed: list[LibraryFolder] = []
        for folder in db.list_folders():
            online = Path(folder.path).is_dir()
            if online == folder.online:
                continue
            db.set_folder_online(folder.id, online)
            if not online:
                db.set_folder_sources_state(folder.id, SourceState.OFFLINE)
            flipped = db.get_folder(folder.id)
            assert flipped is not None
            changed.append(flipped)
        return changed


@pytest.fixture
def fakes() -> Fakes:
    return Fakes()


def _job(
    db: LibraryDB, settings: LibrarySettings, fakes: Fakes, *, poll_interval_s: float = 60.0, debounce_s: float = 5.0
) -> LibraryJob:
    return LibraryJob(
        db,
        settings,
        scan=fakes.scan,
        enrich=fakes.enrich,
        check_online=fakes.check_online,
        scan_folder=fakes.scan_folder,
        poll_interval_s=poll_interval_s,
        debounce_s=debounce_s,
    )


async def _until(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)


async def test_start_scans_then_enriches_and_reports_progress(
    db: LibraryDB, settings: LibrarySettings, fakes: Fakes
) -> None:
    fakes.scan_gate = threading.Event()
    job = _job(db, settings, fakes)
    assert job.status().running is False
    await job.start()
    try:
        await _until(lambda: job.status().phase == "walking" and job.status().total == 2)
        status = job.status()
        assert status.running is True and status.done == 1 and status.started_at is not None
        fakes.scan_gate.set()
        await _until(lambda: not job.status().running)
        assert fakes.calls == ["scan full=False", "enrich"]
        done = job.status()
        assert done.phase == "idle" and done.finished_at is not None and done.finished_at >= (done.started_at or 0)
    finally:
        await job.stop()


async def test_request_scan_while_running_queues_one_follow_up_run(
    db: LibraryDB, settings: LibrarySettings, fakes: Fakes
) -> None:
    job = _job(db, settings, fakes)
    # Not started yet: nothing can run.
    assert job.request_scan() is False
    fakes.scan_gate = threading.Event()
    await job.start()
    try:
        await _until(lambda: fakes.calls == ["scan full=False"])  # the startup scan is in the scanner
        # Mid-run requests (a folder added, a retype) coalesce into one follow-up, full if any asked.
        assert job.request_scan() is True
        assert job.request_scan(full=True) is True
        assert job.request_scan() is True
        fakes.scan_gate.set()
        await _until(lambda: fakes.calls.count("enrich") == 2 and not job.status().running)
        assert fakes.calls == ["scan full=False", "enrich", "scan full=True", "enrich"]
        fakes.scan_gate = None
        # Idle: accepted from another thread too (the way a threadpool route calls it), and
        # `running` is already true when it returns, before the runner task got to run.
        assert await asyncio.to_thread(job.request_scan, False) is True
        assert job.status().running is True
        await _until(lambda: fakes.calls.count("enrich") == 3)
        assert fakes.calls[-2:] == ["scan full=False", "enrich"]
    finally:
        await job.stop()


async def test_a_failing_scan_is_logged_and_the_job_stays_usable(
    db: LibraryDB, settings: LibrarySettings, fakes: Fakes, caplog: pytest.LogCaptureFixture
) -> None:
    fakes.scan_error = OSError("folder vanished mid-scan")
    job = _job(db, settings, fakes)
    with caplog.at_level(logging.ERROR, logger="maneki.video.library.job"):
        await job.start()
        try:
            await _until(lambda: not job.status().running and "enrich" in fakes.calls)
            assert any("scan failed" in r.getMessage() and r.exc_info for r in caplog.records)
            assert job.request_scan() is True
            await _until(lambda: fakes.calls.count("enrich") == 2)
            assert db.list_folders()[0].online is True
            assert job.status().running is False
        finally:
            await job.stop()


async def test_poller_flips_a_folder_offline_then_scans_it_when_it_returns(
    db: LibraryDB, settings: LibrarySettings, fakes: Fakes, movies: Path
) -> None:
    folder = db.upsert_folder(movies, FolderType.MOVIES)
    db.set_folder_online(folder.id, True)
    movie, _ = db.get_or_create_movie(title="Heat", fallback_key="movie:heat")
    source = db.insert_source(folder.id, "Heat.mkv", size=1, mtime=1.0, fingerprint="1:a", probe=SourceProbe())
    db.link_source(movie.id, source.id)
    job = _job(db, settings, fakes, poll_interval_s=0.05)
    await job.start()
    try:
        await _until(lambda: not job.status().running)
        assert folder.id in job._watchers

        unplugged = movies.with_name("Movies.unplugged")
        movies.rename(unplugged)

        def offline() -> bool:
            current = db.get_folder(folder.id)
            return current is not None and not current.online

        await _until(offline)
        moved = db.get_source(source.id)
        item = db.get_item(movie.id)
        assert moved is not None and moved.state == SourceState.OFFLINE
        assert item is not None and item.connected is False
        await _until(lambda: folder.id not in job._watchers)
        assert fakes.folder_scans == []

        unplugged.rename(movies)
        await _until(lambda: fakes.folder_scans == [folder.id])
        await _until(lambda: not job.status().running)
        back = db.get_item(movie.id)
        current = db.get_folder(folder.id)
        assert current is not None and current.online is True
        assert back is not None and back.connected is True
        await _until(lambda: folder.id in job._watchers)
    finally:
        await job.stop()


async def test_a_change_in_a_watched_folder_scans_only_that_folder(
    db: LibraryDB, settings: LibrarySettings, fakes: Fakes, movies: Path
) -> None:
    playing = movies / "Playing.Now.mkv"
    playing.write_bytes(b"x")
    job = _job(db, settings, fakes, debounce_s=0.1)
    await job.start()
    try:
        await _until(lambda: not job.status().running and len(job._watchers) == 1)
        [folder] = db.list_folders()
        # macOS FSEvents can deliver the write above after the watcher starts; let it settle first.
        await asyncio.sleep(0.4)
        await _until(lambda: not job.status().running)
        fakes.folder_scans.clear()
        # Playback only reads the file (every HLS segment opens it): no rescan for that.
        playing.read_bytes()
        await asyncio.sleep(0.4)
        assert fakes.folder_scans == []
        (movies / "New.Movie.2024.mkv").write_bytes(b"x")
        await _until(lambda: fakes.folder_scans == [folder.id])
        await _until(lambda: not job.status().running)
        assert fakes.calls[-2:] == [f"scan_folder {folder.id}", "enrich"]
    finally:
        await job.stop()


async def test_folders_removed_from_config_are_not_watched_or_scanned(
    db: LibraryDB, settings: LibrarySettings, fakes: Fakes, tmp_path: Path
) -> None:
    old = tmp_path / "media" / "Old"
    old.mkdir()
    stale = db.upsert_folder(old, FolderType.MOVIES)
    db.set_folder_online(stale.id, True)
    job = _job(db, settings, fakes)
    await job.start()
    try:
        await _until(lambda: not job.status().running and len(job._watchers) == 1)
        assert stale.id not in job._watchers
        job._queue_folder(stale.id)
        await _until(lambda: not job.status().running)
        assert fakes.folder_scans == []
    finally:
        await job.stop()


async def test_stop_ends_a_running_scan_at_its_next_progress_tick(db: LibraryDB, settings: LibrarySettings) -> None:
    ticks: list[int] = []
    ended = threading.Event()

    def endless(
        db: LibraryDB, settings: LibrarySettings, *, full: bool = False, progress: Progress | None = None
    ) -> None:
        assert progress is not None
        try:
            for n in range(10_000):
                time.sleep(0.005)
                progress("probing", n, 10_000)
                ticks.append(n)
        finally:
            ended.set()

    def enrich(db: LibraryDB, settings: LibrarySettings, *, progress: Progress | None = None) -> None:
        raise AssertionError("enrich must not run after a stop")

    job = LibraryJob(db, settings, scan=endless, enrich=enrich, check_online=Fakes.check_online)
    await job.start()
    await _until(lambda: len(ticks) > 3)
    started = time.monotonic()
    await job.stop()
    assert time.monotonic() - started < 2.0
    assert ended.wait(2) and len(ticks) < 10_000
    assert job.request_scan() is False
