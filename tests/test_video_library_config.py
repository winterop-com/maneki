"""`[library]` settings: TOML + env precedence, validation, data dir, `config show`, folders writer."""

from __future__ import annotations

import os
import tomllib
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from maneki import settings as settings_mod
from maneki.cli import app
from maneki.settings import (
    STARTER_TOML,
    FolderConfig,
    Settings,
    get_settings,
    reset_settings_cache,
    write_library_folders,
)
from maneki.video.library.config import artwork_dir, library_data_dir, library_db_path
from maneki.video.library.models import FolderType

TMDB_SECRET = "tmdb-secret-0123456789abcdef"
TVDB_SECRET = "tvdb-secret-fedcba9876543210"
PIN_SECRET = "pin-secret-42"


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Point the config at a temp file, drop host MANEKI_* env and the XDG data dir."""
    cfg = tmp_path / "maneki.toml"
    monkeypatch.setattr(settings_mod, "config_path", lambda: cfg)
    monkeypatch.setattr("maneki.audio.config.config_dir", lambda: tmp_path)
    Settings.model_config["toml_file"] = str(cfg)
    for key in [k for k in os.environ if k.startswith("MANEKI_")]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    reset_settings_cache()
    yield cfg
    reset_settings_cache()


def _write(cfg: Path, body: str) -> None:
    cfg.write_text(body, encoding="utf-8")
    reset_settings_cache()


def test_defaults_without_section() -> None:
    lib = get_settings().library
    assert lib.folders == []
    assert lib.tmdb_api_key is None and not lib.has_tmdb_key
    assert lib.tvdb_api_key is None and not lib.has_tvdb_key
    assert lib.data_dir is None


def test_toml_section_loads_and_expands_paths(_isolate: Path, tmp_path: Path) -> None:
    _write(
        _isolate,
        '[library]\ntmdb_api_key = "t"\ntvdb_api_key = ""\ndata_dir = "~/lib-data"\n\n'
        '[[library.folders]]\npath = "~/Movies"\ntype = "movies"\n\n'
        '[[library.folders]]\npath = "/Volumes/media/TV/"\ntype = "series"\n',
    )
    lib = get_settings().library
    home = tmp_path / "home"
    assert lib.data_dir == home / "lib-data"
    assert lib.folders == [
        FolderConfig(path=home / "Movies", type=FolderType.MOVIES),
        FolderConfig(path=Path("/Volumes/media/TV"), type=FolderType.SERIES),
    ]
    assert lib.has_tmdb_key
    assert not lib.has_tvdb_key  # empty string counts as unset


def test_env_beats_toml_for_keys_and_data_dir(_isolate: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(_isolate, '[library]\ntmdb_api_key = "from-toml"\ntvdb_api_key = "tvdb-toml"\ndata_dir = "/srv/toml"\n')
    monkeypatch.setenv("MANEKI_TMDB_API_KEY", "from-env")
    monkeypatch.setenv("MANEKI_TVDB_PIN", "1234")
    monkeypatch.setenv("MANEKI_LIBRARY_DATA_DIR", "~/env-data")
    reset_settings_cache()
    lib = get_settings().library
    assert lib.tmdb_api_key == "from-env"
    assert lib.tvdb_api_key == "tvdb-toml"  # no env: TOML stands
    assert lib.tvdb_pin == "1234"
    assert lib.data_dir == tmp_path / "home" / "env-data"


def test_library_root_env_does_not_break_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # MANEKI_LIBRARY is the CLI's root path, not JSON for the [library] section.
    monkeypatch.setenv("MANEKI_LIBRARY", str(tmp_path))
    reset_settings_cache()
    assert get_settings().library.folders == []


@pytest.mark.parametrize(
    ("folder", "fragment"),
    [
        ('path = "/media/Movies"\ntype = "music"', "type"),
        ('path = "relative/Movies"\ntype = "movies"', "absolute"),
    ],
)
def test_invalid_folder_rejected(_isolate: Path, folder: str, fragment: str) -> None:
    _write(_isolate, f"[[library.folders]]\n{folder}\n")
    with pytest.raises(ValidationError, match=fragment):
        get_settings()


def test_duplicate_folder_path_rejected(_isolate: Path) -> None:
    _write(
        _isolate,
        '[[library.folders]]\npath = "/media/A"\ntype = "movies"\n\n'
        '[[library.folders]]\npath = "/media/A/"\ntype = "series"\n',
    )
    with pytest.raises(ValidationError, match="listed twice"):
        get_settings()


def test_data_dir_precedence(_isolate: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home_default = tmp_path / "home" / ".local" / "share" / "maneki"
    assert library_data_dir() == home_default

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    assert library_data_dir() == tmp_path / "xdg" / "maneki"

    _write(_isolate, '[library]\ndata_dir = "/srv/maneki"\n')
    assert library_data_dir() == Path("/srv/maneki")
    assert library_db_path() == Path("/srv/maneki/library.db")
    assert artwork_dir() == Path("/srv/maneki/artwork")


def test_config_show_reports_keys_as_set_never_their_value(_isolate: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(
        _isolate,
        f'[library]\ntmdb_api_key = "{TMDB_SECRET}"\ntvdb_pin = "{PIN_SECRET}"\n\n'
        '[[library.folders]]\npath = "/media/Movies"\ntype = "movies"\n',
    )
    monkeypatch.setenv("MANEKI_TVDB_API_KEY", TVDB_SECRET)
    reset_settings_cache()
    result = CliRunner().invoke(app, ["config", "show"])
    assert result.exit_code == 0, result.output
    out = result.stdout
    for secret in (TMDB_SECRET, TVDB_SECRET, PIN_SECRET):
        assert secret not in out
    assert "tmdb_api_key: set" in out
    assert "tvdb_api_key: set" in out
    assert "movies  /media/Movies" in out


def test_config_show_reports_missing_keys(_isolate: Path) -> None:
    result = CliRunner().invoke(app, ["config", "show"])
    assert result.exit_code == 0, result.output
    assert "tmdb_api_key: not set" in result.stdout
    assert "tvdb_api_key: not set" in result.stdout


def test_starter_config_library_example_loads() -> None:
    # Uncommenting the example section gives a valid config.
    start = STARTER_TOML.index("# [library]")
    example = "\n".join(line.removeprefix("# ").removeprefix("#") for line in STARTER_TOML[start:].splitlines())
    lib = Settings.model_validate(tomllib.loads(example)).library
    assert [f.type for f in lib.folders] == [FolderType.MOVIES, FolderType.SERIES]


def test_write_library_folders_preserves_rest_of_file(_isolate: Path) -> None:
    _write(
        _isolate,
        "# top comment\n"
        '[library]\ntmdb_api_key = "keep"\n\n'
        '[[library.folders]]\npath = "/old/Movies"\ntype = "movies"\n\n'
        "# --- Logging ---\n"
        '[logging]\nlevel = "DEBUG"\n\n'
        '[[users]]\nname = "alice"\npassword = "pw"\n',
    )
    write_library_folders(
        [
            FolderConfig(path=Path("/new/Movies"), type=FolderType.MOVIES),
            FolderConfig(path=Path('/new/TV "quoted"'), type=FolderType.SERIES),
        ]
    )
    body = _isolate.read_text(encoding="utf-8")
    assert "/old/Movies" not in body
    assert "# top comment" in body and "# --- Logging ---" in body
    s = get_settings()
    assert s.library.tmdb_api_key == "keep"
    assert s.logging.level == "DEBUG"
    assert [u.name for u in s.users] == ["alice"]
    assert [(f.path, f.type) for f in s.library.folders] == [
        (Path("/new/Movies"), FolderType.MOVIES),
        (Path('/new/TV "quoted"'), FolderType.SERIES),
    ]

    write_library_folders([])
    assert get_settings().library.folders == []
    assert get_settings().library.tmdb_api_key == "keep"


def test_write_library_folders_creates_missing_file(_isolate: Path) -> None:
    write_library_folders([FolderConfig(path=Path("/m"), type=FolderType.MOVIES)])
    assert tomllib.loads(_isolate.read_text(encoding="utf-8")) == {
        "library": {"folders": [{"path": "/m", "type": "movies"}]}
    }


@pytest.mark.parametrize("folders", [[FolderConfig(path=Path("/b"), type=FolderType.MOVIES)], []])
def test_write_library_folders_refuses_inline_array(_isolate: Path, folders: list[FolderConfig]) -> None:
    # Also for an empty list: stripping only the blocks would leave the inline folders configured.
    original = '[library]\nfolders = [{ path = "/a", type = "movies" }]\n'
    _write(_isolate, original)
    with pytest.raises(ValueError, match="inline"):
        write_library_folders(folders)
    assert _isolate.read_text(encoding="utf-8") == original


def test_write_library_folders_rejects_duplicates(_isolate: Path) -> None:
    folder = FolderConfig(path=Path("/a"), type=FolderType.MOVIES)
    with pytest.raises(ValidationError, match="listed twice"):
        write_library_folders([folder, folder])
    assert not _isolate.exists()
