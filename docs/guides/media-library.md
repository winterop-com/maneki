# `maneki library` — movie and series library

The movie and series library indexes the folders you allow into a database (`library.db`), so browsing never lists or parses files on request. Every movie and episode remembers where its files are; a file that goes away, or a disk that is unplugged, leaves the item in place marked *not connected*, and it reconnects on its own when the file or disk comes back.

This guide covers the configuration, how to name files so they parse well, the source states, and the `maneki library` commands. The folder browser of [`maneki serve`](serve-unified.md) is separate and unchanged; the `info` / `list` / `inspect` commands are described in [their own guide](library.md).

## Configuration

Library folders live in `maneki.toml` (`maneki config path` prints where), each with a type:

```toml
[library]
# Optional provider keys (TMDB for movies, TVDB v4 for series). Without them the
# library still works from file names and .nfo sidecars, with no online artwork.
tmdb_api_key = ""
tvdb_api_key = ""
# tvdb_pin = ""                       # TVDB subscriber PIN, when your key needs one
# data_dir = "~/.local/share/maneki"  # where library.db and artwork/ live

[[library.folders]]
path = "/Volumes/media/Movies"
type = "movies"

[[library.folders]]
path = "/Volumes/media/TV"
type = "series"
```

| Key | Meaning |
| --- | --- |
| `[[library.folders]] path` | Absolute folder (`~` is expanded). Nothing outside the listed folders is indexed. Each path may be listed once. |
| `[[library.folders]] type` | `movies` or `series`. Decides how files under it are read. |
| `[library] data_dir` | Holds `library.db` and `artwork/`. Default `$XDG_DATA_HOME/maneki`, else `~/.local/share/maneki`. Kept apart from the media, so a dead disk never takes progress or matches with it. |
| `tmdb_api_key`, `tvdb_api_key`, `tvdb_pin` | Provider keys for metadata. Environment overrides: `MANEKI_TMDB_API_KEY`, `MANEKI_TVDB_API_KEY`, `MANEKI_TVDB_PIN`, `MANEKI_LIBRARY_DATA_DIR`. |

`maneki config show` prints the folders and whether each key is set (never the key itself).

## Naming files

File names are parsed with [guessit](https://github.com/guessit-io/guessit); the folder names under a library folder count as much as the file name. Layouts that parse well:

### Movies

```
Movies/
  Heat (1995)/
    Heat (1995).mkv                    # or Heat.1995.1080p.BluRay.x264.mkv
    Heat (1995)-trailer.mkv            # extra, skipped
    movie.nfo                          # optional, see below
  Alien.1979.Directors.Cut.720p.mkv    # a file directly in the folder works too
```

- One folder per movie, named `Title (Year)`. The folder wins when the file name says little (`movie.mkv`, `title_t00.mkv`, an obfuscated release name).
- The year matters: two movies with the same title and no year group together until a provider match tells them apart.
- `{tmdb-603}` / `[imdbid-tt0133093]` tags in names are ignored for the title.

### Series

```
TV/
  Severance (2022)/
    tvshow.nfo                         # optional
    Season 01/
      Severance.S01E01.mkv             # S01E01, 1x01 and "01 - Title" all work
      Severance.S01E02E03.mkv          # multi-episode file: linked to E02 and E03
    Specials/
      Severance.S00E01.mkv             # "Specials" and "Season 00" are season 0
```

- The first folder under the library folder is the series; its name (and year) wins over the file names, so every file of a show lands on the same series.
- The season comes from the file (`S01E02`), else from the season folder (`Season 1`, `Series 1`, `S1`).
- A library folder can also be one show: `TV/Season 01/S01E02.mkv` uses the library folder name as the series.
- Episodes numbered without a season (`One Piece - 1071.mkv`) are placed in season 1.
- A file in a series folder with no episode number is **not indexed**; the scan lists it under errors so you can rename it.

### Skipped

Hidden files and folders (dot names, including `.Trashes` and macOS `._` stubs), the server's `.maneki/` cache, `.git/`, files whose extension is not a video one, and extras: `sample` files, Plex-style suffixes (`-trailer`, `-featurette`, `-behindthescenes`, `-deleted`, `-interview`, `-scene`, `-short`, `-other`, `-extra`) and extras folders (`Extras`, `Featurettes`, `Trailers`, `Behind The Scenes`, `Deleted Scenes`, `Interviews`, `Scenes`, `Shorts`, `Other`, `Samples`).

### `.nfo` sidecars

Kodi `.nfo` files are read, never written:

- Movie: `<name>.nfo`, else `movie.nfo`, next to the file.
- Series: `tvshow.nfo` in the series folder (or a season folder).
- Episode: `<name>.nfo` next to the file (a multi-episode file may hold several `<episodedetails>`).

A provider id in an `.nfo` (`<uniqueid type="tmdb|tvdb|imdb">`, the legacy id tags, or a provider URL) pins the item: it is matched by that id and marked `nfo`, and online matching never replaces it. Titles, year, plot, genres and rating from the `.nfo` are used for the item as well.

## Sources and their states

Each file is a *source*. A movie can have several (a 1080p and a 4K copy on two disks), an episode too, and a multi-episode file is a source of each of its episodes. The default source to play is the best connected one: highest resolution, then a codec that plays without transcoding, then bitrate.

| State | Meaning |
| --- | --- |
| `connected` | Seen by the last scan of its folder. Playable. |
| `missing` | The folder was online but the file was not there. The time it went missing is kept. |
| `offline` | The whole folder is unreachable (disk unplugged, share not mounted). |

A folder is online when its path exists and is a directory. For a path under `/Volumes/<name>` the volume must also be mounted, so the empty folder an unmounted volume can leave behind (or a remount as `/Volumes/<name> 1`) reads as offline. Scanning an offline folder only marks its sources `offline`; items, metadata and watch progress are never touched. An item is *connected* when at least one of its sources is.

### Moves and renames

Every source has a fingerprint: the file size plus a SHA-256 of its first and last MiB. When a scan finds a file at a new path whose fingerprint belongs to a `missing` or `offline` source, or to a source whose old path no longer exists, that source is re-attached: same source, new path, same movie or episode, nothing probed again. This covers renames, moves between library folders and disks, and a volume re-added under a new path. A file that turns up beside its original (two copies) becomes a second source.

### What a rescan reads

Scans are incremental. A file whose size and modification time match the database is only marked as seen: it is not read or probed. New and changed files are fingerprinted (2 MiB read) and probed with `ffprobe` (duration, resolution, codecs, bitrate, text subtitles and subtitle sidecars). A file whose modification time changed but whose content did not is fingerprinted and keeps its stored probe. The first scan of a large library over USB or a NAS reads about 2 MiB per file.

## Commands

### `maneki library scan [--folder PATH] [--full]`

Scans every configured folder, or one with `--folder` (it must be a configured folder), into the library DB. Works without a running server; a server running at the same time keeps answering, since the scan commits in small batches.

- `--full` fingerprints and probes every file again instead of only new and changed ones (after an `ffprobe` upgrade, or when stream info looks wrong).

```
library DB /home/me/.local/share/maneki/library.db

Library scan
┏━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━┳━━━━━━━━┳━━━━━━━┳━━━━━━━━━┳━━━━━━━┳━━━━━━━━━┳━━━━━━━━━━━┳━━━━━━━━┳━━━━━━┓
┃ folder                 ┃ type   ┃ state  ┃ added ┃ changed ┃ moved ┃ missing ┃ unchanged ┃ errors ┃ time ┃
┡━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━╇━━━━━━━━╇━━━━━━━╇━━━━━━━━━╇━━━━━━━╇━━━━━━━━━╇━━━━━━━━━━━╇━━━━━━━━╇━━━━━━┩
│ /Volumes/media/Movies  │ movies │ online │    12 │       0 │     1 │       0 │       830 │      0 │ 2.1s │
│ /Volumes/media/TV      │ series │ online │     3 │       0 │     0 │       2 │      4120 │      1 │ 3.4s │
└────────────────────────┴────────┴────────┴───────┴─────────┴───────┴─────────┴───────────┴────────┴──────┘

/Volumes/media/TV  1 errors
  Some Show/Season 01/making of.mkv: no season or episode number in the file name; not indexed
```

`moved` counts re-attached sources. A file moved to a folder that is scanned after its old one shows up once as `missing` in the old folder's row and once as `moved` in the new one; it ends up connected at its new path. Errors never stop the scan: a file that cannot be read, vanishes mid-scan or has no episode number is listed and the rest is indexed.

### `maneki library status [--unmatched]`

Per folder: online state, items, and sources per state, plus library totals. It only reads the database (nothing on disk is touched), so it also works while a disk is unplugged.

```
┏━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━┳━━━━━━━━━┳━━━━━━━┳━━━━━━━━━━━┳━━━━━━━━━┳━━━━━━━━━┳━━━━━━━━━━━━━━━━━━┓
┃ folder                ┃ type   ┃ state   ┃ items ┃ connected ┃ missing ┃ offline ┃ last scan        ┃
┡━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━╇━━━━━━━━━╇━━━━━━━╇━━━━━━━━━━━╇━━━━━━━━━╇━━━━━━━━━╇━━━━━━━━━━━━━━━━━━┩
│ /Volumes/media/Movies │ movies │ online  │   840 │       842 │       0 │       0 │ 2026-10-22 18:02 │
│ /Volumes/backup/TV    │ series │ offline │  4100 │         0 │       0 │    4122 │ 2026-10-20 09:13 │
└───────────────────────┴────────┴─────────┴───────┴───────────┴─────────┴─────────┴──────────────────┘
840 movies  96 series  4,100 episodes  12 movies/series not connected
57 unmatched (`--unmatched` lists them)
```

- `--unmatched` lists the movies and series that have no provider id yet and are grouped by their fallback key (`movie:heat:1995`, `series:severance 2022`).
- A folder still in the database but no longer in `maneki.toml` is shown as `(not configured)`; its sources are kept.
