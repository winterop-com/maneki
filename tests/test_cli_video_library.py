"""`maneki library scan` / `status` against a throwaway library and config."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from maneki.cli import app
from maneki.video.library import metadata as metadata_mod
from maneki.video.library import scanner
from maneki.video.library.models import SourceProbe


@pytest.fixture
def runner() -> CliRunner:
    # Wide enough that a long temp path (macOS /var/folders/...) stays on one table row.
    return CliRunner(env={"COLUMNS": "400"})


@pytest.fixture
def library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Movies + series folders, a config pointing at them, and a stub probe."""
    from maneki.settings import Settings, reset_settings_cache

    movies = tmp_path / "Movies"
    tv = tmp_path / "TV"
    for path in (
        movies / "Heat (1995)" / "Heat.1995.mkv",
        movies / "Alien (1979)" / "Alien.mkv",
        tv / "Severance" / "Season 01" / "Severance.S01E01.mkv",
        tv / "Severance" / "Season 01" / "extras-reel.mkv",
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(path.name.encode() * 64)
    (movies / "Alien (1979)" / "movie.nfo").write_text(
        '<movie><title>Alien</title><uniqueid type="tmdb">348</uniqueid></movie>', encoding="utf-8"
    )
    config = tmp_path / "maneki.toml"
    config.write_text(
        f"""
[library]
data_dir = "{tmp_path / "data"}"

[[library.folders]]
path = "{movies}"
type = "movies"

[[library.folders]]
path = "{tv}"
type = "series"
""",
        encoding="utf-8",
    )
    monkeypatch.setitem(Settings.model_config, "toml_file", str(config))
    reset_settings_cache()
    monkeypatch.setattr(scanner, "probe_source", lambda path: SourceProbe(duration_s=1.0, width=640, height=360))
    monkeypatch.setenv("COLUMNS", "200")
    return tmp_path


def test_scan_then_status(runner: CliRunner, library: Path) -> None:
    scan = runner.invoke(app, ["library", "scan"])

    assert scan.exit_code == 0, scan.output
    assert str(library / "data" / "library.db") in scan.output
    movies_row = next(line for line in scan.output.splitlines() if f"{library / 'Movies'} " in line)
    assert movies_row.split("│")[4].strip() == "2"  # added
    assert "extras-reel.mkv: no season or episode number" in scan.output

    again = runner.invoke(app, ["library", "scan"])
    movies_row = next(line for line in again.output.splitlines() if f"{library / 'Movies'} " in line)
    assert [cell.strip() for cell in movies_row.split("│")[4:10]] == ["0", "0", "0", "0", "2", "0"]

    status = runner.invoke(app, ["library", "status"])

    assert status.exit_code == 0, status.output
    assert "2 movies  1 series  1 episodes" in status.output
    assert "2 unmatched" in status.output  # Heat and the series; Alien is pinned by its .nfo
    assert "online" in status.output


def test_status_unmatched_lists_items_on_a_fallback_key(runner: CliRunner, library: Path) -> None:
    runner.invoke(app, ["library", "scan"])

    result = runner.invoke(app, ["library", "status", "--unmatched"])

    assert result.exit_code == 0, result.output
    assert "movie:heat:1995" in result.output
    assert "series:severance" in result.output
    assert "Alien" not in result.output.split("Unmatched", 1)[1]


def test_scan_then_matches_and_reports_disabled_providers(runner: CliRunner, library: Path) -> None:
    # No keys in this config: the matcher runs keyless and says why each provider was skipped.
    result = runner.invoke(app, ["library", "scan"])

    assert result.exit_code == 0, result.output
    metadata = result.output.split("Metadata", 1)[1]
    assert "matched 0  unmatched 0  failed 0  artwork 0  artwork failed 0" in metadata
    assert "disabled tmdb: no API key configured" in metadata
    assert "disabled tvdb: no API key configured" in metadata


def test_scan_no_metadata_skips_matching(runner: CliRunner, library: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def enrich_pending(*args: object, **kwargs: object) -> None:
        raise AssertionError("--no-metadata must not match")

    monkeypatch.setattr(metadata_mod, "enrich_pending", enrich_pending)
    result = runner.invoke(app, ["library", "scan", "--no-metadata"])

    assert result.exit_code == 0, result.output
    assert "Metadata" not in result.output


def test_scan_one_folder(runner: CliRunner, library: Path) -> None:
    result = runner.invoke(app, ["library", "scan", "--folder", str(library / "TV")])

    assert result.exit_code == 0, result.output
    assert str(library / "TV") in result.output
    assert f"{library / 'Movies'} " not in result.output


def test_scan_unknown_folder_fails_and_lists_configured(runner: CliRunner, library: Path) -> None:
    result = runner.invoke(app, ["library", "scan", "--folder", str(library / "Elsewhere")])

    assert result.exit_code == 1
    assert "is not a configured library folder" in result.output
    assert str(library / "Movies") in result.output


def test_offline_folder_is_reported(runner: CliRunner, library: Path) -> None:
    runner.invoke(app, ["library", "scan"])
    (library / "TV").rename(library / "TV-unplugged")

    result = runner.invoke(app, ["library", "scan"])
    status = runner.invoke(app, ["library", "status"])

    assert result.exit_code == 0, result.output
    tv_row = next(line for line in status.output.splitlines() if f"{library / 'TV'} " in line)
    assert "offline" in tv_row
    assert tv_row.split("│")[7].strip() == "1"  # offline sources


def test_scan_without_folders_explains(runner: CliRunner) -> None:
    result = runner.invoke(app, ["library", "scan"])

    assert result.exit_code == 1
    assert "No library folders configured" in result.output


def test_status_before_any_scan(runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MANEKI_LIBRARY_DATA_DIR", str(tmp_path / "fresh"))
    from maneki.settings import reset_settings_cache

    reset_settings_cache()
    result = runner.invoke(app, ["library", "status"])

    assert result.exit_code == 0
    assert "No library DB yet" in result.output
    assert not (tmp_path / "fresh" / "library.db").exists()
