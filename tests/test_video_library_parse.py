"""Library file name parsing: movies, episodes, fallback keys and extras on real-world paths."""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath

import pytest

from maneki.video.library.parse import (
    ParsedEpisode,
    ParsedMovie,
    fallback_key,
    is_bucket_dir,
    is_extra,
    normalize_title,
    parse_episode,
    parse_movie,
    series_folder,
)

MOVIES = PurePosixPath("/media/Movies")
TV = PurePosixPath("/media/TV")


# (path under MOVIES, title, year, edition, part)
MOVIE_CASES: list[tuple[str, str, int | None, str | None, int | None]] = [
    ("Movie (2019)/Movie.2019.1080p.mkv", "Movie", 2019, None, None),
    ("Movie (2019)/movie.mkv", "Movie", 2019, None, None),
    ("Movie (2019)/title_t00.mkv", "Movie", 2019, None, None),
    ("The Matrix (1999)/tm-1080p.mkv", "The Matrix", 1999, None, None),
    (
        "The Matrix (1999)/The.Matrix.1999.2160p.UHD.BluRay.x265.10bit.HDR.DTS-HD.MA.5.1-SWTYBLZ.mkv",
        "The Matrix",
        1999,
        None,
        None,
    ),
    (
        "2001 A Space Odyssey (1968)/2001.A.Space.Odyssey.1968.1080p.BluRay.x264-GRP.mkv",
        "2001 A Space Odyssey",
        1968,
        None,
        None,
    ),
    ("2001 A Space Odyssey (1968)/2001 A Space Odyssey (1968).mkv", "2001 A Space Odyssey", 1968, None, None),
    ("1917 (2019)/1917.2019.1080p.WEB-DL.mkv", "1917", 2019, None, None),
    ("Blade Runner 2049 (2017)/Blade Runner 2049 (2017).mkv", "Blade Runner 2049", 2017, None, None),
    ("Zack Snyder/300.2006.1080p.mkv", "300", 2006, None, None),
    ("Heat.1995.1080p.BluRay.x264-GRP/grp-heat-1080p.mkv", "Heat", 1995, None, None),
    ("Some.Movie.2010.1080p.BluRay.x264-GRP/abcd.mkv", "Some Movie", 2010, None, None),
    ("Movie.2019.Directors.Cut.1080p.BluRay.mkv", "Movie", 2019, "Director's Cut", None),
    ("Movie (2019)/Movie (2019) {edition-Extended}.mkv", "Movie", 2019, "Extended", None),
    ("Movie.2019.Remastered.Directors.Cut.mkv", "Movie", 2019, "Remastered, Director's Cut", None),
    ("Movie (2019)/Movie (2019) - Part 2.mkv", "Movie", 2019, None, 2),
    ("Movie (2019)/CD1/movie.cd1.avi", "Movie", 2019, None, 1),
    ("Movie (2019) {tmdb-12345}/Movie (2019) {tmdb-12345}.mkv", "Movie", 2019, None, None),
    ("Movie (2019) [imdbid-tt1234567]/movie.mkv", "Movie", 2019, None, None),
    ("Amélie (2001)/Amélie.mkv", "Amélie", 2001, None, None),
    ("Les Misérables (2012)/Les.Miserables.2012.720p.mkv", "Les Miserables", 2012, None, None),
    ("Some Film Without A Year.mkv", "Some Film Without A Year", None, None, None),
    ("Collection/Some.Film.Without.Year.720p.WEB.mkv", "Some Film Without Year", None, None, None),
    ("Mr. Robot Movie/mr.robot.movie.mkv", "mr robot movie", None, None, None),
]


@pytest.mark.parametrize(("rel", "title", "year", "edition", "part"), MOVIE_CASES)
def test_parse_movie(rel: str, title: str, year: int | None, edition: str | None, part: int | None) -> None:
    assert parse_movie(MOVIES / rel, MOVIES) == ParsedMovie(title=title, year=year, edition=edition, part=part)


def test_parse_movie_flat_root_never_uses_the_library_folder_name() -> None:
    parsed = parse_movie(MOVIES / "movie.mkv", MOVIES)
    assert parsed.title == "movie"
    assert parsed.year is None


def test_parse_movie_without_root_uses_parent_folder() -> None:
    assert parse_movie(PurePosixPath("/x/Alien (1979)/movie.mkv")) == ParsedMovie(title="Alien", year=1979)


# (path under TV, series_title, season, episodes, year, episode_title, absolute)
EPISODE_CASES: list[tuple[str, str, int | None, list[int], int | None, str | None, bool]] = [
    ("Show/Season 01/Show.S01E02.mkv", "Show", 1, [2], None, None, False),
    ("Show/Season 01/S01E02.mkv", "Show", 1, [2], None, None, False),
    ("Show/Season 1/Show.1x02.mkv", "Show", 1, [2], None, None, False),
    ("Show/Season 01/Show.S01E01E02.720p.HDTV.x264-GRP.mkv", "Show", 1, [1, 2], None, None, False),
    ("Show/Season 01/Show.S01E01-E03.mkv", "Show", 1, [1, 2, 3], None, None, False),
    ("Show/Season 01/Show - S01E01-03 - Triple.mkv", "Show", 1, [1, 2, 3], None, "Triple", False),
    ("Show (2005)/Season 01/Show.S01E01.mkv", "Show", 1, [1], 2005, None, False),
    ("Show (2014)/Season 01/Show.2014.S01E01.mkv", "Show", 1, [1], 2014, None, False),
    ("Show/Specials/Show.S00E01.mkv", "Show", 0, [1], None, None, False),
    ("Show/Season 00/01 - Unaired Pilot.mkv", "Show", 0, [1], None, "Unaired Pilot", False),
    ("Show/Specials/Show - Special 01.mkv", "Show", 0, [1], None, None, False),
    ("Show/Season 02/02 - The Second One.mkv", "Show", 2, [2], None, "The Second One", False),
    ("Show/Season 03/Show - 05.mkv", "Show", 3, [5], None, None, False),
    ("Show/S01E02 - Pilot.mkv", "Show", 1, [2], None, "Pilot", False),
    (
        "Breaking Bad/Season 05/Breaking.Bad.S05E14.Ozymandias.1080p.BluRay.x264-ROVERS.mkv",
        "Breaking Bad",
        5,
        [14],
        None,
        "Ozymandias",
        False,
    ),
    ("Doctor Who (2005)/Series 1/Doctor.Who.2005.S01E01.Rose.mkv", "Doctor Who", 1, [1], 2005, "Rose", False),
    ("24/Season 01/24.S01E01.mkv", "24", 1, [1], None, None, False),
    ("1883/Season 1/1883.S01E01.1883.1080p.mkv", "1883", 1, [1], None, "1883", False),
    ("The Office (US)/Season 2/The.Office.US.S02E01.mkv", "The Office (US)", 2, [1], None, None, False),
    ("Show.Name.S01.1080p.WEB-GRP/Show.Name.S01E01.1080p.WEB-GRP.mkv", "Show Name", 1, [1], None, None, False),
    ("Show {tvdb-12345}/Season 01/Show.S01E01.mkv", "Show", 1, [1], None, None, False),
    ("Show/Season 2/Show.S01E03.mkv", "Show", 1, [3], None, None, False),
    ("Show.S01E04.mkv", "Show", 1, [4], None, None, False),
    ("The.Office.US.S02E01.mkv", "The Office (US)", 2, [1], None, None, False),
    ("One Piece/One Piece - 1071.mkv", "One Piece", None, [1071], None, None, True),
    (
        "Jujutsu Kaisen/[SubsPlease] Jujutsu Kaisen - 24 (1080p) [ABCD1234].mkv",
        "Jujutsu Kaisen",
        None,
        [24],
        None,
        None,
        True,
    ),
    ("Show/[Erai-raws] Show - 05v2 [720p].mkv", "Show", None, [5], None, None, True),
]


@pytest.mark.parametrize(("rel", "series", "season", "episodes", "year", "episode_title", "absolute"), EPISODE_CASES)
def test_parse_episode(
    rel: str,
    series: str,
    season: int | None,
    episodes: list[int],
    year: int | None,
    episode_title: str | None,
    absolute: bool,
) -> None:
    assert parse_episode(TV / rel, TV) == ParsedEpisode(
        series_title=series,
        season=season,
        episodes=episodes,
        year=year,
        episode_title=episode_title,
        absolute=absolute,
    )


def test_parse_episode_without_episode_number_is_none() -> None:
    assert parse_episode(TV / "Daily/Daily.Show.2024.03.05.mkv", TV) is None
    assert parse_episode(TV / "Show/Season 01/Behind the Show.mkv", TV) is None


def test_parse_episode_library_folder_is_the_show() -> None:
    root = PurePosixPath("/media/Breaking Bad")
    parsed = parse_episode(root / "Season 01/S01E02.mkv", root)
    assert parsed is not None
    assert (parsed.series_title, parsed.season, parsed.episodes) == ("Breaking Bad", 1, [2])


def test_parse_episode_without_root_prefers_file_title_and_fills_from_folders() -> None:
    named = parse_episode(PurePosixPath("/dl/misc/Show.Name.S02E03.mkv"))
    assert named is not None and named.series_title == "Show Name"
    unnamed = parse_episode(PurePosixPath("/x/Show (2010)/Season 02/S02E03.mkv"))
    assert unnamed is not None
    assert (unnamed.series_title, unnamed.year, unnamed.season, unnamed.episodes) == ("Show", 2010, 2, [3])


def test_same_title_different_year_series_never_share_keys() -> None:
    old = parse_episode(TV / "Show (2005)/Season 01/Show.S01E01.mkv", TV)
    new = parse_episode(TV / "Show (2014)/Season 01/Show.S01E01.mkv", TV)
    assert old is not None and new is not None
    assert old.series_key() != new.series_key()
    assert old.episode_keys() != new.episode_keys()


def test_episodes_of_one_show_group_under_the_series_folder() -> None:
    names = [
        "Show (2010)/Season 01/Show.S01E01.720p.mkv",
        "Show (2010)/Season 01/show.name.s01e02.mkv",
        "Show (2010)/Season 02/S02E01.mkv",
        "Show (2010)/Specials/Show.2010.S00E01.mkv",
    ]
    keys = {p.series_key() for p in (parse_episode(TV / n, TV) for n in names) if p is not None}
    assert keys == {"series:show 2010"}


def test_fallback_keys() -> None:
    assert normalize_title("  Amélie: Le Fabuleux—Destin d'Amélie_Poulain! ") == (
        "amelie le fabuleux destin d amelie poulain"
    )
    assert normalize_title("STRASSE") == normalize_title("Straße")
    assert fallback_key("movie", "The Matrix", year=1999) == "movie:the matrix:1999"
    assert fallback_key("movie", "Some Film") == "movie:some film:-"
    assert fallback_key("series", "Breaking Bad") == "series:breaking bad"
    assert fallback_key("series", "Doctor Who", year=2005) == "series:doctor who 2005"
    assert fallback_key("episode", "Breaking Bad", season=5, episode=14) == "episode:breaking bad:S05E14"
    assert fallback_key("episode", "Show", season=1, episode=102) == "episode:show:S01E102"
    assert fallback_key("episode", "One Piece", season=None, episode=1071) == "episode:one piece:A1071"
    with pytest.raises(ValueError):
        fallback_key("episode", "Show", season=1)


def test_parsed_model_keys() -> None:
    assert ParsedMovie(title="Amélie", year=2001).fallback_key() == "movie:amelie:2001"
    ep = parse_episode(TV / "Show/Season 01/Show.S01E01E02.mkv", TV)
    assert ep is not None
    assert ep.series_key() == "series:show"
    assert ep.episode_keys() == ["episode:show:S01E01", "episode:show:S01E02"]


@pytest.mark.parametrize(
    ("path", "root", "expected"),
    [
        ("/media/Movies/Movie (2019)/Extras/Making Of.mkv", MOVIES, True),
        ("/media/Movies/Movie (2019)/Featurettes/Visual Effects.mkv", MOVIES, True),
        ("/media/Movies/Movie (2019)/Behind The Scenes/Day 1.mkv", MOVIES, True),
        ("/media/Movies/Movie (2019)/Trailers/Teaser.mkv", MOVIES, True),
        ("/media/Movies/Movie (2019)/Movie (2019)-trailer.mkv", MOVIES, True),
        ("/media/Movies/Movie (2019)/Movie (2019)-featurette.mkv", MOVIES, True),
        ("/media/Movies/Movie (2019)/sample.mkv", MOVIES, True),
        ("/media/Movies/Movie.2019.1080p-GRP/movie.2019.1080p-grp-sample.mkv", MOVIES, True),
        ("/media/Movies/Movie.2019.1080p-GRP/Sample/movie.2019.1080p-grp.mkv", MOVIES, True),
        ("/media/TV/Show/Season 01/Extras/Bloopers.mkv", TV, True),
        ("/media/Movies/Movie (2019)/Movie (2019).mkv", MOVIES, False),
        ("/media/TV/Extras/Season 01/Extras.S01E01.mkv", TV, False),
        ("/media/TV/E/Extras/Season 01/Extras.S01E01.mkv", TV, False),
        ("/media/TV/S/Show/Season 01/Extras/Bloopers.mkv", TV, True),
        ("/media/Movies/0-9/007.Complete.Set/1.Dr. No.1962/Trailers/Teaser.mkv", MOVIES, True),
        ("/media/TV/Other/Season 01/Other.S01E01.mkv", TV, False),
        ("/media/Movies/Sample Size (2020)/Sample Size (2020).mkv", MOVIES, False),
        ("/media/Movies/Free Samples (2012)/Free.Samples.2012.mkv", MOVIES, False),
    ],
)
def test_is_extra(path: str, root: PurePosixPath, expected: bool) -> None:
    assert is_extra(PurePosixPath(path), root) is expected


def test_is_extra_without_root_checks_only_the_parent_folder() -> None:
    assert is_extra(PurePosixPath("/Volumes/Other/Movies/Alien (1979)/Alien.mkv")) is False
    assert is_extra(PurePosixPath("/Volumes/media/Alien (1979)/Extras/Deleted.mkv")) is True


def test_odd_names_never_crash() -> None:
    for name in ["", ".mkv", "....mkv", "[][][].mkv", "()().mkv", "-.mkv", "S.mkv", "E01.mkv", "0000.mkv", "🎬.mkv"]:
        parse_movie(MOVIES / "x" / name, MOVIES)
        parse_episode(TV / "x" / name, TV)


# --- bucketed library (`MOVIES/<A..Z, 0-9>/...`, `SERIES/<A..Z>/<Show>/...`) ---

SERIES = PurePosixPath("/Volumes/media/SERIES")
BUCKET_MOVIES = PurePosixPath("/Volumes/media/MOVIES")
BOND = "0-9/007.James.Bond.Complete.Set.1962-2015.1080p.BluRay.x264-ETRG"


@pytest.mark.parametrize("name", ["A", "z", "7", "Ø", "#", "_", "0-9", "A-C", "a - f", " B "])
def test_bucket_dirs(name: str) -> None:
    assert is_bucket_dir(name)


@pytest.mark.parametrize("name", ["", "AB", "24", "A-Team", "9-1-1", "Season 1", "V (2009)", "0-9-A"])
def test_not_bucket_dirs(name: str) -> None:
    assert not is_bucket_dir(name)


# (path under SERIES, series_title, season, episodes, year)
BUCKET_EPISODE_CASES: list[tuple[str, str, int | None, list[int], int | None]] = [
    (
        "A/A Knight of the Seven Kingdoms/A.Knight.of.the.Seven.Kingdoms.S01E02.1080p.WEB.h264-ETHEL.mkv",
        "A Knight of the Seven Kingdoms",
        1,
        [2],
        None,
    ),
    (
        "A/Ancient Aliens/Ancient Aliens S22E01 Skulls of the Gods 1080p WEB-DL-RAWR.mkv",
        "Ancient Aliens",
        22,
        [1],
        None,
    ),
    (
        "R/Robin Hood/Robin.Hood.2025.S01E08.1080p.x265-ELiTE/Robin.Hood.2025.S01E08.1080p.mkv",
        "Robin Hood",
        1,
        [8],
        None,
    ),
    ("B/Breaking Bad (2008)/Season 05/Breaking.Bad.S05E14.mkv", "Breaking Bad", 5, [14], 2008),
    ("0-9/1883/Season 1/1883.S01E01.mkv", "1883", 1, [1], None),
    ("S/Show.Name.S01E04.1080p.WEB.mkv", "Show Name", 1, [4], None),
    ("S/S01E04.mkv", "S01E04", 1, [4], None),
]


@pytest.mark.parametrize(("rel", "series", "season", "episodes", "year"), BUCKET_EPISODE_CASES)
def test_parse_episode_skips_bucket_folders(
    rel: str, series: str, season: int | None, episodes: list[int], year: int | None
) -> None:
    parsed = parse_episode(SERIES / rel, SERIES)
    assert parsed is not None
    assert (parsed.series_title, parsed.season, parsed.episodes, parsed.year) == (series, season, episodes, year)


def test_shows_in_one_bucket_never_share_a_series() -> None:
    names = [
        "F/Fallout 2024/Fallout.2024.S02E03.1080p.x265-ELiTE.mkv",
        "F/Fallout 2024/fallout.2024.s02e04.multi.1080p.web.h264-higgsboson.mkv",
        "F/Futurama/Season 13/Futurama.S13E01.mkv",
        "F/Frasier.2023.S02E01.mkv",
    ]
    keys = [p.series_key() for p in (parse_episode(SERIES / n, SERIES) for n in names) if p is not None]
    assert keys == ["series:fallout 2024", "series:fallout 2024", "series:futurama", "series:frasier 2023"]


def test_parse_episode_without_root_skips_bucket_folders() -> None:
    parsed = parse_episode(PurePosixPath("/x/S/S01E04.mkv"))
    assert parsed is not None and parsed.series_title == "S01E04"


@pytest.mark.parametrize(
    ("rel", "expected"),
    [
        ("F/Fallout 2024/Fallout.2024.S02E03.mkv", "F/Fallout 2024"),
        ("B/Breaking Bad/Season 05/Breaking.Bad.S05E14.mkv", "B/Breaking Bad"),
        ("0-9/24/Season 01/Extras/Bloopers.mkv", "0-9/24"),
        ("Show/Season 01/Show.S01E01.mkv", "Show"),
        ("Season 01/S01E01.mkv", ""),
        ("S/Show.S01E04.mkv", None),
        ("Show.S01E04.mkv", None),
        ("A/Season 01/S01E01.mkv", None),
    ],
)
def test_series_folder(rel: str, expected: str | None) -> None:
    assert series_folder(SERIES / rel, SERIES) == (None if expected is None else SERIES / expected)


def test_series_folder_outside_the_library_folder_is_none() -> None:
    assert series_folder(PurePosixPath("/elsewhere/Show/x.mkv"), SERIES) is None


# (path under MOVIES, title, year)
BUCKET_MOVIE_CASES: list[tuple[str, str, int | None]] = [
    (f"{BOND}/1.Dr. No.1962/DR.No.1962.1080p.BluRay.x264.AC3-Ozlem.mp4", "DR No", 1962),
    (f"{BOND}/18.GoldenEye.1995/GoldenEye.1995.1080p.BluRay.x264.AAC-Ozlem.mp4", "GoldenEye", 1995),
    # A file straight in the box set: its own name wins, never `Complete Set`.
    (f"{BOND}/Casino.Royale.1080p.BluRay.x264.mkv", "Casino Royale", None),
    (f"{BOND}/CD1/Casino.Royale.1080p.BluRay.x264.mkv", "Casino Royale", None),
    ("A/Alien Quadrilogy (1979-1997)/Aliens.1080p.mkv", "Aliens", None),
    ("A/Anaconda 2025 1080p WEB-DL HEVC x265 5.1 BONE.mkv", "Anaconda", 2025),
    ("A/movie.mkv", "movie", None),
    ("H/Heat.1995.1080p.BluRay.x264-GRP/grp-heat-1080p.mkv", "Heat", 1995),
    ("H/Heat (1995)/title_t00.mkv", "Heat", 1995),
    # A box set's numbered movie folder names the movie better than the scene file name.
    (f"{BOND}/3.Goldfinger.1964/007.James.Bond.Goldfinger.1964.1080p.BluRay.x264.AC3-Ozlem.mp4", "Goldfinger", 1964),
    (f"{BOND}/14.Octopussy.1983/James.Bond.007.Octopussy.1983.1080p.BluRay.x264.AAC-Ozlem.mp4", "Octopussy", 1983),
    (
        f"{BOND}/23. Quantum.of.Solace.2008/007.James.Bond.Quantum.of.Solace.2008.1080p.BluRay.x264.AAC-Ozlem.mp4",
        "Quantum of Solace",
        2008,
    ),
    # The release's file name itself lost "Man".
    (
        f"{BOND}/9.The.Man.with.the.Golden.Gun.1974/007.James.Bond.The.with.the.Golden.Gun.1974.1080p.BluRay.x264.AC3-Ozlem.mp4",
        "The Man with the Golden Gun",
        1974,
    ),
    # Another year in the folder: the file keeps its own title.
    (f"{BOND}/4.Thunderball.1965/007.James.Bond.Thunderball.1983.mkv", "007 James Bond Thunderball", 1983),
    # The set number is part of the title when the file name has it too.
    ("F/Fast Saga Collection/2.Fast.2.Furious.2003/2.Fast.2.Furious.2003.1080p.mkv", "2 Fast 2 Furious", 2003),
    # Same year and one title runs inside the other: the folder's fuller title wins over guessit's.
    ("K/Kick-Ass 2 (2013) [1080p]/Kick-Ass.2.2013.1080p.BluRay.x264.YIFY.mp4", "Kick-Ass 2", 2013),
    (
        "M/Mission Impossible - Dead Reckoning Part One (2023) [1080p] [WEBRip] [5.1] [YTS.MX]/"
        "Mission.Impossible.-.Dead.Reckoning.Part.One.2023.1080p.WEBRip.x264.AAC5.1-[YTS.MX].mp4",
        "Mission Impossible - Dead Reckoning Part One",
        2023,
    ),
    ("G/Goldfinger (1964)/007.James.Bond.Goldfinger.1964.1080p.mkv", "Goldfinger", 1964),
    # A same-year folder with other words (a franchise folder) never renames the file's movie.
    ("M/Marvel (2008)/Iron.Man.2008.1080p.mkv", "Iron Man", 2008),
]


@pytest.mark.parametrize(("rel", "title", "year"), BUCKET_MOVIE_CASES)
def test_parse_movie_skips_bucket_and_collection_folders(rel: str, title: str, year: int | None) -> None:
    parsed = parse_movie(BUCKET_MOVIES / rel, BUCKET_MOVIES)
    assert (parsed.title, parsed.year) == (title, year)


def test_parse_movie_without_root_never_uses_a_bucket_folder() -> None:
    assert parse_movie(PurePosixPath("/Volumes/media/MOVIES/A/movie.mkv")).title == "movie"


@pytest.mark.skipif("MANEKI_PARSE_SAMPLE" not in os.environ, reason="set MANEKI_PARSE_SAMPLE=movies=DIR,series=DIR")
def test_print_real_library_sample(capsys: pytest.CaptureFixture[str]) -> None:
    """Checkpoint helper: `MANEKI_PARSE_SAMPLE=movies=/Volumes/media/Movies uv run pytest -s -k real_library`."""
    exts = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".wmv", ".webm"}
    for spec in os.environ["MANEKI_PARSE_SAMPLE"].split(","):
        kind, _, folder = spec.partition("=")
        root = Path(folder)
        files = sorted(p for p in root.rglob("*") if p.suffix.lower() in exts and not p.name.startswith("."))[:200]
        with capsys.disabled():
            for f in files:
                rel = f.relative_to(root)
                if is_extra(f, root):
                    print(f"[extra]  {rel}")
                elif kind == "movies":
                    print(f"[movie]  {rel}\n         {parse_movie(f, root)}")
                else:
                    print(f"[series] {rel}\n         {parse_episode(f, root)}")
