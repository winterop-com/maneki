"""`maneki library` - index the configured movie and series folders into `library.db`.

Works without a running server: `scan` walks the `[[library.folders]]` of
`maneki.toml` into the library DB in the data dir and then matches what is new
against TMDB/TVDB (`--no-metadata` skips that), `status` reads it back.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer
from rich.console import Console
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TaskID, TextColumn, TimeElapsedColumn
from rich.table import Table

from maneki.settings import get_settings
from maneki.video.library.config import FolderConfig, LibrarySettings, library_db_path
from maneki.video.library.db import LibraryDB
from maneki.video.library.models import ItemCardRow, ItemKind, MatchState

if TYPE_CHECKING:
    # The scanner pulls in guessit; imported by `scan` only so `maneki --help` stays quick.
    from maneki.video.library.metadata import EnrichReport
    from maneki.video.library.models import Progress as ScanProgress
    from maneki.video.library.scanner import ScanReport

library_app = typer.Typer(
    name="library",
    no_args_is_help=True,
    rich_markup_mode="rich",
    help=(
        "Movie and series library: scan the configured library folders of maneki.toml into the library DB "
        "and show what it holds."
    ),
)

# Errors listed per folder before the rest are summarised as a count.
_MAX_ERRORS_SHOWN = 20
# Page size when reading every movie and series for `status`.
_PAGE = 500


def _settings_or_exit(console: Console) -> LibrarySettings:
    settings = get_settings().library
    if not settings.folders:
        console.print(
            "[yellow]No library folders configured.[/] Add [cyan]\\[\\[library.folders]][/] entries "
            "(path + type) to maneki.toml; see `maneki config path`."
        )
        raise typer.Exit(code=1)
    return settings


def _pick_folder(settings: LibrarySettings, wanted: Path, console: Console) -> FolderConfig:
    path = Path(os.path.normpath(wanted.expanduser().absolute()))
    for configured in settings.folders:
        if configured.path == path:
            return configured
    console.print(f"[red]{path} is not a configured library folder.[/] Configured:")
    for configured in settings.folders:
        console.print(f"  {configured.path}  [dim]({configured.type.value})[/]")
    raise typer.Exit(code=1)


@library_app.command("scan")
def scan_cmd(
    folder: Annotated[
        Path | None,
        typer.Option("--folder", help="Scan only this configured folder (default: every configured folder)."),
    ] = None,
    full: Annotated[
        bool,
        typer.Option("--full", help="Fingerprint and ffprobe every file again, not only new or changed ones."),
    ] = False,
    no_metadata: Annotated[
        bool,
        typer.Option("--no-metadata", help="Only scan the files; skip matching and artwork (TMDB/TVDB)."),
    ] = False,
) -> None:
    """Scan the configured folders (new, changed, moved and missing files), then fetch metadata and artwork."""
    from maneki.video.library.metadata import enrich_pending
    from maneki.video.library.scanner import check_folders_online, scan_folder, sync_folders

    console = Console()
    settings = _settings_or_exit(console)
    targets = [_pick_folder(settings, folder, console)] if folder is not None else list(settings.folders)
    db_path = library_db_path(settings)
    console.print(f"[dim]library DB[/] {db_path}")
    results: list[tuple[FolderConfig, ScanReport]] = []
    enriched: EnrichReport | None = None
    with LibraryDB.open(db_path) as db:
        sync_folders(db, settings)
        check_folders_online(db)
        with Progress(
            TextColumn("{task.description}"),
            BarColumn(),
            MofNCompleteColumn(),
            TimeElapsedColumn(),
            console=console,
            transient=True,
        ) as bar:
            for configured in targets:
                row = db.get_folder_by_path(configured.path)
                if row is None:
                    continue
                task = bar.add_task(f"walking {configured.path.name}", total=None)
                on_progress = _progress_to(bar, task, configured.path.name)
                results.append((configured, scan_folder(db, row, full=full, progress=on_progress)))
                bar.remove_task(task)
            if not no_metadata:
                task = bar.add_task("matching", total=None)
                enriched = enrich_pending(db, settings, progress=_progress_to(bar, task, "metadata"))
                bar.remove_task(task)
    _print_reports(console, results)
    if enriched is not None:
        _print_enrich(console, enriched)


def _progress_to(bar: Progress, task: TaskID, label: str) -> ScanProgress:
    def update(phase: str, done: int, total: int) -> None:
        bar.update(task, description=f"{phase} {label}", completed=done, total=total or None)

    return update


def _print_reports(console: Console, results: list[tuple[FolderConfig, ScanReport]]) -> None:
    table = Table(title="[bold]Library scan[/bold]", title_justify="left", title_style="cyan")
    table.add_column("folder", style="cyan", overflow="fold")
    table.add_column("type")
    table.add_column("state")
    for name in ("added", "changed", "moved", "missing", "unchanged", "errors"):
        table.add_column(name, justify="right")
    table.add_column("time", justify="right", style="dim")
    for configured, report in results:
        state = "[green]online[/]" if report.online else "[yellow]offline[/]"
        table.add_row(
            str(configured.path),
            configured.type.value,
            state,
            f"{report.added:,}",
            f"{report.changed:,}",
            f"{report.reattached:,}",
            f"[yellow]{report.missing:,}[/]" if report.missing else "0",
            f"{report.unchanged:,}",
            f"[red]{len(report.errors):,}[/]" if report.errors else "0",
            f"{report.duration_s:.1f}s",
        )
    console.print(table)
    for configured, report in results:
        if not report.errors:
            continue
        console.print(f"\n[bold yellow]{configured.path}[/]  [dim]{len(report.errors)} errors[/]")
        for error in report.errors[:_MAX_ERRORS_SHOWN]:
            console.print(f"  {error}", markup=False, highlight=False)
        if len(report.errors) > _MAX_ERRORS_SHOWN:
            console.print(f"  [dim]... {len(report.errors) - _MAX_ERRORS_SHOWN} more[/]")

    relinked = sum(report.relinked for _, report in results)
    if relinked:
        console.print(f"\n[dim]{relinked:,} files moved to items of their folder's new type[/]")


def _print_enrich(console: Console, report: EnrichReport) -> None:
    console.print("\n[bold cyan]Metadata[/]")
    console.print(
        f"  matched {report.matched:,}  unmatched {report.unmatched:,}  "
        + (f"[red]failed {report.failed:,}[/]" if report.failed else "failed 0")
        + f"  artwork {report.artwork:,}  "
        + (f"[yellow]artwork failed {report.artwork_failed:,}[/]" if report.artwork_failed else "artwork failed 0")
        + f"  [dim]{report.duration_s:.1f}s[/]"
    )
    for message in report.messages:
        console.print(f"  [yellow]disabled[/] {message}", highlight=False)


def _all_cards(db: LibraryDB, kind: ItemKind) -> Iterator[ItemCardRow]:
    offset = 0
    while True:
        page = db.list_items(kind, offset=offset, limit=_PAGE)
        yield from page.items
        offset += len(page.items)
        if not page.items or offset >= page.total:
            return


def _when(ts: float | None) -> str:
    if ts is None:
        return "[dim]never[/]"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


@library_app.command("status")
def status_cmd(
    unmatched: Annotated[
        bool,
        typer.Option("--unmatched", help="List movies and series still on a fallback key (no provider id)."),
    ] = False,
) -> None:
    """Per-folder online state and source counts, plus library totals."""
    console = Console()
    settings = get_settings().library
    db_path = library_db_path(settings)
    if not db_path.is_file():
        console.print(f"[yellow]No library DB yet at {db_path}.[/] Run `maneki library scan` first.")
        return
    configured = {f.path for f in settings.folders}
    with LibraryDB.open(db_path) as db:
        table = Table(title=f"[bold]{db_path}[/bold]", title_justify="left", title_style="cyan")
        table.add_column("folder", style="cyan", overflow="fold")
        table.add_column("type")
        table.add_column("state")
        table.add_column("items", justify="right")
        table.add_column("connected", justify="right")
        table.add_column("missing", justify="right")
        table.add_column("offline", justify="right")
        table.add_column("last scan", style="dim")
        for folder in db.list_folders():
            counts = db.folder_counts(folder.id)
            connected = counts.sources - counts.missing - counts.offline
            name = folder.path if Path(folder.path) in configured else f"{folder.path} [dim](not configured)[/]"
            table.add_row(
                name,
                folder.type.value,
                "[green]online[/]" if folder.online else "[yellow]offline[/]",
                f"{counts.items:,}",
                f"{connected:,}",
                f"[yellow]{counts.missing:,}[/]" if counts.missing else "0",
                f"[yellow]{counts.offline:,}[/]" if counts.offline else "0",
                _when(folder.last_scan_at),
            )
        console.print(table)

        movies = list(_all_cards(db, ItemKind.MOVIE))
        series = list(_all_cards(db, ItemKind.SERIES))
        episodes = sum(card.episode_count or 0 for card in series)
        offline_items = sum(1 for card in movies + series if not card.item.connected)
        console.print(
            f"[bold]{len(movies):,}[/] movies  [bold]{len(series):,}[/] series  [bold]{episodes:,}[/] episodes"
            f"  [dim]{offline_items:,} movies/series not connected[/]"
        )
        waiting = [c.item for c in movies + series if c.item.match_state is MatchState.UNMATCHED]
        if not unmatched:
            if waiting:
                console.print(f"[dim]{len(waiting):,} unmatched (`--unmatched` lists them)[/]")
            return
        if not waiting:
            console.print("[green]Every movie and series has a provider id.[/]")
            return
        listing = Table(title=f"[bold]Unmatched[/bold]  [dim]{len(waiting):,}[/]", title_justify="left")
        listing.add_column("kind", style="cyan")
        listing.add_column("title")
        listing.add_column("year", justify="right")
        listing.add_column("fallback key", style="dim")
        listing.add_column("connected")
        for item in sorted(waiting, key=lambda i: (i.kind.value, i.sort_title)):
            listing.add_row(
                item.kind.value,
                item.title,
                str(item.year) if item.year else "",
                item.fallback_key or "",
                "yes" if item.connected else "[yellow]no[/]",
            )
        console.print(listing)
