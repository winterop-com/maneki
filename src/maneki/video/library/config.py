"""`[library]` settings and where the library keeps its data.

The section lives in `maneki.toml` beside the plural `[libraries]` roots:

    [library]
    tmdb_api_key = "..."
    tvdb_api_key = "..."
    # tvdb_pin = "..."
    # data_dir = "~/.local/share/maneki"

    [[library.folders]]
    path = "/Volumes/media/Movies"
    type = "movies"

`maneki.settings` embeds `LibrarySettings` as `Settings.library` and overlays
`MANEKI_TMDB_API_KEY`, `MANEKI_TVDB_API_KEY`, `MANEKI_TVDB_PIN` and
`MANEKI_LIBRARY_DATA_DIR` on top of the file.

The data dir holds `library.db` and `artwork/`. It is independent of the
served root and of every media volume, so a dead disk never takes the index
(progress, manual matches) with it.
"""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator

from maneki.video.library.models import FolderType

LIBRARY_DB_NAME = "library.db"
ARTWORK_DIR_NAME = "artwork"


class FolderConfig(BaseModel):
    """One `[[library.folders]]` entry: an absolute folder and what it holds."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    path: Path
    type: FolderType

    @field_validator("path", mode="after")
    @classmethod
    def _expand(cls, value: Path) -> Path:
        expanded = Path(os.path.normpath(Path(str(value)).expanduser()))
        if not expanded.is_absolute():
            raise ValueError(f"library folder must be an absolute path: {value}")
        return expanded


class LibrarySettings(BaseModel):
    """`[library]`: provider keys, data dir and the folders that may be indexed."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    tmdb_api_key: str | None = None
    tvdb_api_key: str | None = None
    tvdb_pin: str | None = None
    data_dir: Path | None = None
    folders: list[FolderConfig] = Field(default_factory=list)

    @field_validator("data_dir", mode="after")
    @classmethod
    def _expand_data_dir(cls, value: Path | None) -> Path | None:
        return Path(str(value)).expanduser() if value is not None else None

    @field_validator("folders", mode="after")
    @classmethod
    def _unique_paths(cls, value: list[FolderConfig]) -> list[FolderConfig]:
        seen: set[Path] = set()
        for folder in value:
            if folder.path in seen:
                raise ValueError(f"library folder listed twice: {folder.path}")
            seen.add(folder.path)
        return value

    @property
    def has_tmdb_key(self) -> bool:
        """A non-empty TMDB key is configured."""
        return bool(self.tmdb_api_key)

    @property
    def has_tvdb_key(self) -> bool:
        """A non-empty TVDB key is configured."""
        return bool(self.tvdb_api_key)


def _settings() -> LibrarySettings:
    # Imported here: `maneki.settings` imports this module for the models.
    from maneki.settings import get_settings

    return get_settings().library


def library_data_dir(settings: LibrarySettings | None = None) -> Path:
    """`[library] data_dir`, else `$XDG_DATA_HOME/maneki`, else `~/.local/share/maneki`."""
    configured = (settings or _settings()).data_dir
    if configured is not None:
        return configured
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / "maneki"


def library_db_path(settings: LibrarySettings | None = None) -> Path:
    """`<data_dir>/library.db`."""
    return library_data_dir(settings) / LIBRARY_DB_NAME


def artwork_dir(settings: LibrarySettings | None = None) -> Path:
    """`<data_dir>/artwork`."""
    return library_data_dir(settings) / ARTWORK_DIR_NAME
