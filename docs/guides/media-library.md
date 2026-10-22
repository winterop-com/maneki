# `maneki library` — movie and series library

The movie and series library indexes the folders you allow into a database (`library.db`), so browsing never lists or parses files on request. Every movie and episode remembers where its files are; a file that goes away, or a disk that is unplugged, leaves the item in place marked *not connected*, and it reconnects on its own when the file or disk comes back.

This guide covers the configuration, how to name files so they parse well, the source states, metadata matching, what `maneki serve` does with the library, the admin screens of the web client, and the `maneki library` commands. The folder browser of [`maneki serve`](serve-unified.md) is separate and unchanged; the `info` / `list` / `inspect` commands are described in [their own guide](library.md).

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

The TMDB key is the v3 "API key" of a TMDB account. A TVDB v4 key is either a company key or a *user-supported* key; a user-supported key only works together with the PIN of a TVDB subscriber, so set `tvdb_pin` too. A rejected key (wrong key, or a user-supported key without a PIN) turns TVDB off for that run; the scan reports it and series keep their parsed titles.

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
- A folder holding several movies (`007.James.Bond.Complete.Set.1962-2015`, `Alien Quadrilogy`, `Box Set`, a year range) never names the movie inside; the file name or the movie's own subfolder does.
- When the file and its movie folder give the same year but different titles, the folder's title wins if the folder sits in such a collection folder (`3.Goldfinger.1964` beats `007.James.Bond.Goldfinger.1964.mp4`; the set number `3.` is dropped unless the file name starts with it too, as in `2.Fast.2.Furious`) or if one title runs inside the other (`Kick-Ass 2 (2013)` beats a file guessit reads as `Ass 2`). A same-year folder with other words (`Marvel (2008)/Iron.Man.2008.mkv`) leaves the file's title alone.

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

- The first folder under the library folder (skipping bucket folders, see below) is the series; its name (and year) wins over the file names, so every file of a show lands on the same series.
- The season comes from the file (`S01E02`), else from the season folder (`Season 1`, `Series 1`, `S1`).
- A library folder can also be one show: `TV/Season 01/S01E02.mkv` uses the library folder name as the series.
- Episodes numbered without a season (`One Piece - 1071.mkv`) are placed in season 1.
- A file in a series folder with no episode number is **not indexed**; the scan lists it under errors so you can rename it.

### Bucket folders

A library sorted into alphabetical buckets works as is:

```
MOVIES/0-9/28 Years Later (2025)/28.Years.Later.2025.1080p.mkv
MOVIES/A/Anaconda 2025 1080p WEB-DL.mkv
SERIES/F/Fallout 2024/Season 2/Fallout.2024.S02E03.mkv
```

A folder named with one letter or digit, `#`, `_`, or a range (`0-9`, `A-C`) is a bucket: it never names a movie or a show and is skipped when the series folder is looked for (`SERIES/F/Fallout 2024` above). A file loose in a bucket takes its title from its own name, and generic sidecars in a bucket (`movie.nfo`, `poster.jpg`, `tvshow.nfo`) belong to no title.

### Skipped

Hidden files and folders (dot names, including `.Trashes` and macOS `._` stubs), the server's `.maneki/` cache, `.git/`, files whose extension is not a video one, and extras: `sample` files, Plex-style suffixes (`-trailer`, `-featurette`, `-behindthescenes`, `-deleted`, `-interview`, `-scene`, `-short`, `-other`, `-extra`) and extras folders (`Extras`, `Featurettes`, `Trailers`, `Behind The Scenes`, `Deleted Scenes`, `Interviews`, `Scenes`, `Shorts`, `Other`, `Samples`).

### `.nfo` sidecars

Kodi `.nfo` files are read, never written:

- Movie: `<name>.nfo`, else `<name>.<ext>.nfo` (`Movie.mkv.nfo`), else `movie.nfo`, next to the file. A scene release `.nfo` that is not XML still pins the movie when it holds an IMDb or TMDB URL.
- Series: `tvshow.nfo` in the series folder (or a season folder), never in a bucket above it.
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

### When a folder changes type

Changing a folder from `movies` to `series` (or back), in `maneki.toml` or on the [folders screen](#folders), re-reads its files the next time the folder is scanned: a file still linked to a movie in a folder that is now `series` (or to an episode in a folder that is now `movies`) is unlinked and resolved again under the new type. Movies, episodes, seasons and series left without any file are deleted, **watch progress on them included**. An item that still has a file in another folder keeps it, and its progress. A file in a `series` folder with no episode number is listed under errors and not linked to anything.

## Metadata

After the files are indexed, new movies and series are matched online:

- Movies against [TMDB](https://www.themoviedb.org/), series against [TheTVDB](https://thetvdb.com/) (v4). Seasons and episodes get their names, plots, air dates and stills from the series' TVDB record; no season or episode is created that has no file.
- An item pinned by an `.nfo` id is fetched by that id and never searched; the text of the `.nfo` wins over the provider's.
- Anything else is searched by its parsed title and year. The title must equal the parsed one, ignoring case, punctuation, apostrophes (scene names write `Dont Tell Larry` for *Don't Tell Larry*), a leading article and `&`/`and`, and the years must be at most one apart. A series takes only the top result, compared on its title or original title. A movie checks the first three results whose year fits, in TMDB's order (a re-release or a making-of can rank above the film), and also accepts one of TMDB's alternative titles (`The Brothers Grimsby` for *Grimsby*, `X-Men 2` for *X2*). Otherwise the item stays *unmatched* on its parsed title and is searched again after a week; an unmatched movie whose file parses to a different title since its scan (the naming rules improved) is searched with that title too.
- A series folder named with a bare year (`Fallout 2024`) is searched under its full name first, so titles like `1883` or `Blade Runner 2049` still match; when that finds nothing, it is searched again as `Fallout` with the year 2024.
- Posters, backdrops, season posters and episode stills are stored once, resized, under `<data_dir>/artwork/`. Art next to the files (`poster.jpg`, `folder.jpg`, `fanart.jpg`, `<name>-poster.jpg`, `season01-poster.jpg`, `<name>-thumb.jpg`, ...) wins over the provider's. A movie's `<name>.jpg` beside `<name>.mkv` (as release folders ship it) is its poster when no Kodi name is there.
- Without keys nothing is fetched: titles come from file and folder names and `.nfo` files, and local art is still used. A provider that is offline or answers with errors is skipped for the run and tried again on the next one.

`maneki library scan` matches after scanning; the server matches after each of its scans.

## In `maneki serve`

The server opens `library.db` at start, even before any folder is configured, so the first folder can be added from the web client without a restart. While it runs:

- **Startup scan.** One scan of every configured folder, then metadata, in the background. The web client shows its progress in the library strip.
- **Watchers.** Each online folder is watched; a file added, changed, moved or removed scans that folder again about 5 seconds after the last change, then matches what is new. Playing a file does not trigger a scan.
- **Mount poller.** Every 60 seconds the server checks whether each folder is online. A folder whose disk went away flips to offline at once: its sources become `offline` and its items show as *not connected* (Play is disabled, the other copy plays if there is one). When it comes back, that folder is scanned and its items reconnect.
- **Playback.** A movie or episode plays its default source through the same HLS pipeline as the folder browser. The server checks the file on every request; a file deleted while it plays answers *not connected*, the source becomes `missing`, and the player offers another connected copy when there is one.
- **Only one scan at a time.** A Rescan, or a folder added or changed, while a scan runs is queued as one more scan after it.

`library.db` and `artwork/` live in the data dir (`[library] data_dir`, default `$XDG_DATA_HOME/maneki` or `~/.local/share/maneki`), never next to the media. `/capabilities` reports `library: true` once at least one folder is configured; the web client shows the Library entry then.

## Admin

Admins (every user on a `--no-auth` server) get these in the web client; the server refuses them to everyone else.

### Rescan

The Rescan button in the library strip scans every folder and then matches; it is disabled while a scan runs. A rescan is incremental (see [What a rescan reads](#what-a-rescan-reads)).

### Fix match

On a movie's page, on a series' page, and on an episode's page (as *Fix series match*): a search over TMDB (movies) or TVDB (series), started with the current title and year. Picking a result pins the item to it (*Matched by hand*), fetches its metadata and artwork, and is never undone by a scan or by automatic matching. When another item already has that id (two copies that parsed differently), the two become one item with both sources; watch progress is kept.

Without the provider's key the dialog says which key to set and searches nothing. A provider that fails, or rejects the key, shows its error in the dialog.

**Unmatch** puts the item back on its parsed title, with no provider id, metadata or artwork, and marks it as looked up: automatic matching leaves it alone for a week (so it does not take the same wrong result again at the next scan), then tries again. Use Fix match to pin the right one.

### Folders

The folders screen (from the library strip) lists every folder with its full path, online state, counts of items and sources (missing and offline included) and when it was last scanned.

- **Add** takes an absolute path to an existing folder and a type. It is written to `maneki.toml` as a `[[library.folders]]` block (the rest of the file is kept as it is) and scanned at once.
- **Movies / Series** changes the type and starts a scan, which re-reads that folder's files under the new type without fingerprinting or probing them again; see [When a folder changes type](#when-a-folder-changes-type).
- **Remove** drops the folder from `maneki.toml` and the library: its sources go, and so do the items with no file in another folder, watch progress included. Files on disk are never touched.

These edit `maneki.toml` only when its folders are `[[library.folders]]` blocks. A hand-written inline `folders = [...]` array is left alone and the change is refused; rewrite it as blocks first.

### Remove missing

Deletes `missing` sources (folder online, file gone) and the items left without any source, watch progress included. It first shows how many sources and items would go; offline sources are always kept, since their disk may come back.

## Commands

### `maneki library scan [--folder PATH] [--full] [--no-metadata]`

Scans every configured folder, or one with `--folder` (it must be a configured folder), into the library DB, then matches new items online (see [Metadata](#metadata)). Works without a running server; a server running at the same time keeps answering, since the scan commits in small batches.

- `--full` fingerprints and probes every file again instead of only new and changed ones (after an `ffprobe` upgrade, or when stream info looks wrong).
- `--no-metadata` only scans the files.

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

Metadata
  matched 14  unmatched 1  failed 0  artwork 41  artwork failed 0  9.8s
  disabled tvdb: no API key configured, items keep parsed titles and local art
```

`moved` counts re-attached sources. A file moved to a folder that is scanned after its old one shows up once as `missing` in the old folder's row and once as `moved` in the new one; it ends up connected at its new path. Errors never stop the scan: a file that cannot be read, vanishes mid-scan or has no episode number is listed and the rest is indexed. Under *Metadata*, `failed` counts provider errors (tried again next run), and each provider that was not used says why.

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
