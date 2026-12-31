"""Subsonic `search3` (and legacy `search2` alias) — FTS5 with substring fallback."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable
from itertools import islice
from typing import Any

from fastapi import APIRouter, Query, Request

from maneki.audio.serve import search_index
from maneki.audio.serve.app import envelope
from maneki.audio.serve.index import IndexCache
from maneki.audio.serve.payloads import album_payload, artist_summary, song_payload
from maneki.audio.serve.stars import StarStore
from maneki.books.subsonic import author_summary, book_payload, file_payload

router = APIRouter()


def _get_cache(request: Request) -> IndexCache:
    return request.app.state.cache  # type: ignore[no-any-return]


def _get_stars(request: Request) -> StarStore:
    return request.state.stars  # type: ignore[no-any-return]


def _matches(needle: str, haystack: str) -> bool:
    """Multi-token AND match on casefolded strings — fallback when FTS5 is missing."""
    return all(token in haystack for token in needle.split() if token)


def _fold_for_search(text: str) -> str:
    """Text as search compares it: casefolded, without accents, without apostrophes.

    The music index folds this way (`unicode61 remove_diacritics`), and book search, which
    compared raw casefolded text, did not: "brene brown" missed "Brené Brown", and a straight
    apostrophe missed a curly one.
    """
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    bare = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"['\u2019\u2018`]", "", bare)


def _search_tokens(query: str) -> list[str]:
    """The words of a query that can match anything: folded, and with at least a letter or digit."""
    return [tok for tok in _fold_for_search(query).split() if any(ch.isalnum() for ch in tok)]


def book_matches(query: str, *fields: str | None) -> bool:
    """Whether every word of `query` appears somewhere in the book's fields."""
    tokens = _search_tokens(query)
    if not tokens:
        return False
    haystack = " ".join(_fold_for_search(f) for f in fields if f)
    return all(token in haystack for token in tokens)


def _wants_everything(query: str) -> bool:
    """Whether a query is empty. Some clients send two quotation marks for that."""
    return not query.strip().strip("\"'")


def _everything(
    cache: IndexCache,
    *,
    artist_count: int,
    album_count: int,
    song_count: int,
    artist_offset: int = 0,
    album_offset: int = 0,
    song_offset: int = 0,
) -> dict[str, list[dict]]:
    """One page of all artists, albums and songs, for a client that copies the library.

    The order is the one of the index, so it stays the same from page to page. The songs of an
    album are together.
    """

    def page[T](all_of_them: Iterable[T], offset: int, count: int, payload: Callable[[T], dict]) -> list[dict]:
        return [payload(one) for one in islice(all_of_them, offset, offset + count)]

    return {
        "artist": page(cache.artists_by_id, artist_offset, artist_count, lambda ar_id: artist_summary(cache, ar_id)),
        "album": page(
            cache.albums_by_id.values(), album_offset, album_count, lambda album: album_payload(album, with_songs=False)
        ),
        "song": page(cache.tracks_by_id.values(), song_offset, song_count, lambda pair: song_payload(*pair)),
    }


def _search(
    cache: IndexCache,
    *,
    query: str,
    artist_count: int,
    album_count: int,
    song_count: int,
    artist_offset: int = 0,
    album_offset: int = 0,
    song_offset: int = 0,
) -> dict[str, list[dict]]:
    """Pure search — used by both `search3` and `search2` so neither calls the other endpoint."""
    needle = query.strip()
    artists: list[dict] = []
    albums: list[dict] = []
    songs: list[dict] = []
    if not needle:
        return {"artist": artists, "album": albums, "song": songs}

    if cache.fts is not None:
        # FTS5 path — bm25-ranked, prefix-matching tokens, sub-ms on
        # 23k-track libraries. `search_index.query()` returns IDs; we
        # resolve through the cache to build the response payloads.
        if artist_count > 0:
            for ar_id in search_index.query(cache.fts, needle, kind="artist", limit=artist_count, offset=artist_offset):
                if ar_id in cache.artists_by_id:
                    artists.append(artist_summary(cache, ar_id))
        if album_count > 0:
            for al_id in search_index.query(cache.fts, needle, kind="album", limit=album_count, offset=album_offset):
                album = cache.albums_by_id.get(al_id)
                if album is not None:
                    albums.append(album_payload(album, with_songs=False))
        if song_count > 0:
            for tr_id in search_index.query(cache.fts, needle, kind="song", limit=song_count, offset=song_offset):
                pair = cache.tracks_by_id.get(tr_id)
                if pair is not None:
                    songs.append(song_payload(*pair))
        return {"artist": artists, "album": albums, "song": songs}

    # Fallback: SQLite without FTS5 (rare). Original substring scan with
    # alphabetical sort — slow on big libraries but guaranteed to work.
    folded = needle.casefold()
    if artist_count > 0:
        for ar_id, name in cache.artist_name_by_id.items():
            if _matches(folded, name.casefold()):
                artists.append(artist_summary(cache, ar_id))
        artists.sort(key=lambda a: str(a["name"]).casefold())
        artists = artists[artist_offset : artist_offset + artist_count]

    if album_count > 0:
        for album in cache.albums_by_id.values():
            target = (album.tag_album or album.album_dir).casefold()
            if _matches(folded, target):
                albums.append(album_payload(album, with_songs=False))
        albums.sort(key=lambda a: str(a["name"]).casefold())
        albums = albums[album_offset : album_offset + album_count]

    if song_count > 0:
        for album, track in cache.tracks_by_id.values():
            title = (track.title or track.path.stem).casefold()
            if _matches(folded, title):
                songs.append(song_payload(album, track))
        songs.sort(key=lambda s: str(s["title"]).casefold())
        songs = songs[song_offset : song_offset + song_count]

    return {"artist": artists, "album": albums, "song": songs}


@router.api_route("/search3", methods=["GET", "POST", "HEAD"])
@router.api_route("/search3.view", methods=["GET", "POST", "HEAD"], include_in_schema=False)
async def search3(
    request: Request,
    query: str = Query(...),
    artistCount: int = Query(default=20, ge=0, le=500),
    albumCount: int = Query(default=20, ge=0, le=500),
    songCount: int = Query(default=20, ge=0, le=500),
    artistOffset: int = Query(default=0, ge=0),
    albumOffset: int = Query(default=0, ge=0),
    songOffset: int = Query(default=0, ge=0),
) -> dict:
    """Modern (ID3) search across the cached index. Multi-token AND, case-insensitive.

    An empty query gives all the music, page by page, as OpenSubsonic wants it. It gives no
    audiobooks: they are in a music folder of their own.
    """
    page = {
        "artist_count": artistCount,
        "album_count": albumCount,
        "song_count": songCount,
        "artist_offset": artistOffset,
        "album_offset": albumOffset,
        "song_offset": songOffset,
    }
    cache = _get_cache(request)
    result = _everything(cache, **page) if _wants_everything(query) else _search(cache, query=query, **page)
    stars = _get_stars(request)
    for entry in result.get("artist", []):
        stars.enrich(entry)
    for entry in result.get("album", []):
        stars.enrich(entry)
    for entry in result.get("song", []):
        stars.enrich(entry)
    _add_books(request, result, query=query, artist_count=artistCount, album_count=albumCount, song_count=songCount)
    return envelope("searchResult3", result)


def _add_books(
    request: Request,
    result: dict[str, Any],
    *,
    query: str,
    artist_count: int,
    album_count: int,
    song_count: int,
) -> None:
    """Add matching authors, books and book files to a search result, after the music.

    Matching is the same shape as the music search: every token of the query
    has to appear somewhere in the author, the title or the narrator.
    """
    books = getattr(request.app.state, "books", None)
    if books is None:
        return
    if not _search_tokens(query):
        return

    def matches(*fields: str | None) -> bool:
        return book_matches(query, *fields)

    found = [b for b in books.shelf if matches(b.author, b.title, b.narrator, b.series)]
    # A collection's items are songs, so a search reaches them as songs alone.
    found_items = [b for b in books.books if b.collection and matches(b.author, b.title, b.group)]
    if album_count:
        result.setdefault("album", []).extend(
            book_payload(b, with_songs=False, added_s=books.added(b)) for b in found[:album_count]
        )
    if artist_count:
        # An author counts when their own name matches, and when one of their
        # books does: "kahneman thinking" is about that author too.
        names = sorted(
            {b.author for b in found} | {b.author for b in books.shelf if matches(b.author)},
            key=str.casefold,
        )
        result.setdefault("artist", []).extend(author_summary(books, name) for name in names[:artist_count])
    if song_count:
        songs: list[dict[str, Any]] = []
        for book in [*found, *found_items]:
            for number in range(len(book.files)):
                if len(songs) >= song_count:
                    break
                songs.append(file_payload(book, number))
        result.setdefault("song", []).extend(songs)


@router.api_route("/search2", methods=["GET", "POST", "HEAD"])
@router.api_route("/search2.view", methods=["GET", "POST", "HEAD"], include_in_schema=False)
async def search2(
    request: Request,
    query: str = Query(...),
    artistCount: int = Query(default=20, ge=0, le=500),
    albumCount: int = Query(default=20, ge=0, le=500),
    songCount: int = Query(default=20, ge=0, le=500),
) -> dict:
    """Legacy (folder) search — same matching logic, `searchResult2` envelope key."""
    result = _search(
        _get_cache(request),
        query=query,
        artist_count=artistCount,
        album_count=albumCount,
        song_count=songCount,
    )
    return envelope("searchResult2", result)
