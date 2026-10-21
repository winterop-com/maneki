import { ArrowDownWideNarrow, ArrowUpNarrowWide, ChevronLeft } from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'
import { Link, Outlet, useParams, useSearchParams } from 'react-router'

import { MatchAdmin, useRematch } from '@/components/library/Admin'
import { EpisodeRow, EpisodeTile, PosterCard, SeasonTile } from '@/components/library/Cards'
import { Hero } from '@/components/library/Hero'
import { LibraryBar } from '@/components/library/LibraryBar'
import { LibraryNotice } from '@/components/library/Marks'
import { Segmented } from '@/components/Segmented'
import { Skeleton } from '@/components/Skeleton'
import { Spinner } from '@/components/Spinner'
import { Button, buttonVariants } from '@/components/ui/button'
import { Switch } from '@/components/ui/switch'
import { useAnswer } from '@/hooks/use-answer'
import { useScrollMemory } from '@/hooks/use-scroll-memory'
import { useStore } from '@/hooks/use-store'
import { library } from '@/lib/api'
import {
    defaultOrder,
    gridQuery,
    idOf,
    isEpisodeCard,
    paramsOf,
    seriesHref,
    viewOf,
    type GridKind,
    type GridSort,
    type GridView,
} from '@/lib/library'
import { sessionStore } from '@/lib/session'
import type { LibraryEpisodeCard, LibraryItemCard } from '@/lib/types'
import { cn } from '@/lib/utils'

/** How far below the screen the next page is asked for, so the grid never waits at its foot. */
const PREFETCH_MARGIN = '1200px 0px'

/**
 * Every library screen but the player: the strip across the top, and the screen under it.
 *
 * One layout route rather than a strip per screen, so the search box keeps its focus and its
 * words when typing in it moves the address to the results.
 */
export function LibraryLayout() {
    const session = useStore(sessionStore)
    if (session.capabilities?.library !== true) {
        return <LibraryNotice>This server has no movie and series library.</LibraryNotice>
    }
    return (
        <div className="flex min-h-full flex-col">
            <LibraryBar />
            <Outlet />
        </div>
    )
}

/** What a library with nothing in it says: how to give it something. */
function EmptyLibrary() {
    return (
        <LibraryNotice>
            <p className="font-medium text-foreground">Nothing in the library yet.</p>
            <p className="mt-2">
                The library indexes the folders listed under <code>[[library.folders]]</code> in{' '}
                <code>maneki.toml</code>, each typed <code>movies</code> or <code>series</code>. Add one, then
                restart the server or run <code>maneki library scan</code>:
            </p>
            <pre className="mt-3 overflow-x-auto rounded-md bg-muted p-3 text-left font-mono text-xs text-foreground">
                {
                    '[[library.folders]]\npath = "/Volumes/media/Movies"\ntype = "movies"\n\n[[library.folders]]\npath = "/Volumes/media/TV"\ntype = "series"'
                }
            </pre>
            <p className="mt-3">
                Posters and plots need <code>tmdb_api_key</code> and <code>tvdb_api_key</code> under{' '}
                <code>[library]</code>; without them titles come from file names and <code>.nfo</code> files.
            </p>
        </LibraryNotice>
    )
}

/** `/library`: what to carry on with, and what came in. */
export function LibraryHomePage() {
    const home = useAnswer('home', library.home)
    if (home.refusal !== null) return <LibraryNotice>{home.refusal}</LibraryNotice>
    if (home.value === null) {
        return (
            <div className="p-2">
                <Skeleton rows={10} kind="card" />
            </div>
        )
    }
    const { continue_watching: going, recent_movies: movies, recent_episodes: episodes } = home.value
    if (going.length === 0 && movies.length === 0 && episodes.length === 0) return <EmptyLibrary />
    return (
        <div className="flex flex-col gap-4 py-2">
            <Row title="Continue watching" cards={going} />
            <Row title="Recently added movies" cards={movies} />
            <Row title="Recently added episodes" cards={episodes} />
        </div>
    )
}

/** One shelf of the home screen, scrolled sideways. An empty one is not drawn. */
function Row({ title, cards }: { title: string; cards: (LibraryItemCard | LibraryEpisodeCard)[] }) {
    if (cards.length === 0) return null
    return (
        <section aria-label={title}>
            <h2 className="px-3 text-sm font-medium">{title}</h2>
            <ul className="flex snap-x gap-1 overflow-x-auto px-1 pb-1">
                {cards.map((card) =>
                    isEpisodeCard(card) ? (
                        <li key={`e${String(card.id)}`} className="w-60 shrink-0 snap-start sm:w-64">
                            <EpisodeTile card={card} />
                        </li>
                    ) : (
                        <li key={`i${String(card.id)}`} className="w-32 shrink-0 snap-start sm:w-40">
                            <PosterCard card={card} />
                        </li>
                    ),
                )}
            </ul>
        </section>
    )
}

const SORT_OPTIONS = [
    { value: 'title', label: 'Title' },
    { value: 'year', label: 'Year' },
    { value: 'added', label: 'Added' },
] as const

/**
 * `/library/movies` and `/library/series`: every poster, sorted and filtered.
 *
 * THE ADDRESS IS THE VIEW. Sort, order, genre and the connected-only switch live in the query, so
 * Back and Forward walk between views, and a reload or a shared link opens the same one.
 */
export function LibraryGridPage({ kind }: { kind: GridKind }) {
    const [params, setParams] = useSearchParams()
    const view = viewOf(params)
    const genres = useAnswer(kind, () => library.genres(kind === 'movies' ? 'movie' : 'series'))
    const choose = (next: GridView): void => {
        setParams(paramsOf(next))
    }
    const noun = kind === 'movies' ? 'movies' : 'series'

    return (
        <div className="flex flex-1 flex-col">
            <div className="flex flex-wrap items-center gap-x-3 gap-y-2 px-3 py-2">
                <Segmented<GridSort>
                    label="Sort by"
                    value={view.sort}
                    options={SORT_OPTIONS}
                    onChoose={(sort) => choose({ ...view, sort, order: defaultOrder(sort) })}
                />
                <Button
                    variant="outline"
                    size="sm"
                    className="min-h-finger md:min-h-0"
                    aria-label={
                        view.order === 'asc'
                            ? 'Ascending, press for descending'
                            : 'Descending, press for ascending'
                    }
                    title={view.order === 'asc' ? 'Ascending' : 'Descending'}
                    onClick={() => choose({ ...view, order: view.order === 'asc' ? 'desc' : 'asc' })}
                >
                    {view.order === 'asc' ? (
                        <ArrowUpNarrowWide className="size-4" aria-hidden />
                    ) : (
                        <ArrowDownWideNarrow className="size-4" aria-hidden />
                    )}
                </Button>
                <select
                    aria-label="Genre"
                    value={view.genre ?? ''}
                    onChange={(event) => choose({ ...view, genre: event.target.value || null })}
                    className="min-h-finger rounded-lg border border-input bg-field px-2 text-sm md:h-8 md:min-h-0"
                >
                    <option value="">All genres</option>
                    {/* A genre in the address that the server no longer lists is still the view. */}
                    {view.genre !== null && !(genres.value ?? []).includes(view.genre) && (
                        <option value={view.genre}>{view.genre}</option>
                    )}
                    {(genres.value ?? []).map((genre) => (
                        <option key={genre} value={genre}>
                            {genre}
                        </option>
                    ))}
                </select>
                <label className="flex min-h-finger items-center gap-2 text-sm md:min-h-0">
                    <Switch
                        checked={view.connected}
                        onCheckedChange={(connected) => choose({ ...view, connected })}
                    />
                    Connected only
                </label>
            </div>
            <Grid key={`${kind}?${gridQuery(view, 0)}`} kind={kind} view={view} noun={noun} />
        </div>
    )
}

/** What a grid has read so far, kept per view for the session so Back opens where it was left. */
interface Shelf {
    items: LibraryItemCard[]
    total: number
}

const shelves = new Map<string, Shelf>()

/**
 * The cards, a page at a time as the end of them comes into view.
 *
 * Thousands of posters stay smooth because each page is asked for only near the foot of what is
 * drawn, images load lazily, and cards off the screen skip layout (see `PosterCard`).
 */
function Grid({ kind, view, noun }: { kind: GridKind; view: GridView; noun: string }) {
    const key = `${kind}?${gridQuery(view, 0)}`
    const [shelf, setShelf] = useState<Shelf | null>(() => shelves.get(key) ?? null)
    const [refusal, setRefusal] = useState<string | null>(null)
    const reading = useRef(false)
    const held = useRef(shelf)
    const foot = useRef<HTMLDivElement | null>(null)

    const more = useCallback(() => {
        const have = held.current
        if (reading.current || (have !== null && have.items.length >= have.total)) return
        reading.current = true
        library
            .grid(kind, view, have?.items.length ?? 0)
            .then(
                (page) => {
                    const next = { items: [...(held.current?.items ?? []), ...page.items], total: page.total }
                    held.current = next
                    shelves.set(key, next)
                    setShelf(next)
                },
                (error: Error) => {
                    setRefusal(error.message)
                },
            )
            .finally(() => {
                reading.current = false
            })
        // `view` is part of `key`, and this component is keyed on it.
        // oxlint-disable-next-line react/exhaustive-deps
    }, [key, kind])

    useEffect(() => {
        if (held.current === null) more()
    }, [more])

    // Re-made after every page, so a foot still on screen once the page landed asks again.
    const count = shelf?.items.length ?? 0
    useEffect(() => {
        const node = foot.current
        if (node === null) return
        const watcher = new IntersectionObserver(
            (seen) => {
                if (seen.some((entry) => entry.isIntersecting)) more()
            },
            { root: document.querySelector('main'), rootMargin: PREFETCH_MARGIN },
        )
        watcher.observe(node)
        return () => {
            watcher.disconnect()
        }
    }, [count, more])

    useScrollMemory(`library:${key}`, shelf !== null)

    if (refusal !== null && shelf === null) return <LibraryNotice>{refusal}</LibraryNotice>
    if (shelf === null) {
        return (
            <div className="p-2">
                <Skeleton rows={15} kind="card" />
            </div>
        )
    }
    if (shelf.total === 0) {
        return (
            <LibraryNotice>
                {view.connected || view.genre !== null
                    ? `No ${noun} match this filter.`
                    : `No ${noun} in the library yet.`}
            </LibraryNotice>
        )
    }
    return (
        <>
            <p className="px-3 text-xs text-muted-foreground">
                {shelf.total} {noun}
            </p>
            <ul className="grid grid-cols-3 content-start gap-1 p-1 sm:grid-cols-4 md:grid-cols-5 lg:grid-cols-6 xl:grid-cols-8">
                {shelf.items.map((card) => (
                    <li key={card.id}>
                        <PosterCard card={card} />
                    </li>
                ))}
            </ul>
            <div ref={foot} aria-hidden className="h-px" />
            {shelf.items.length < shelf.total &&
                (refusal === null ? (
                    <Spinner label={`Loading more ${noun}`} />
                ) : (
                    <div className="flex justify-center p-4">
                        <Button
                            variant="outline"
                            size="sm"
                            onClick={() => {
                                setRefusal(null)
                                more()
                            }}
                        >
                            {refusal} Try again
                        </Button>
                    </div>
                ))}
        </>
    )
}

/** `/library/series/:seriesId`: the show, and its seasons. */
export function LibrarySeriesPage() {
    const id = idOf(useParams().seriesId)
    const detail = useAnswer(id === null ? null : `series:${String(id)}`, () => library.item(id ?? 0))
    const seasons = useAnswer(id === null ? null : `seasons:${String(id)}`, () => library.seasons(id ?? 0))
    const { replaced, onMatched } = useRematch(id ?? 0)
    if (id === null) return <LibraryNotice>No such series.</LibraryNotice>
    const refusal = detail.refusal ?? seasons.refusal
    if (refusal !== null) return <LibraryNotice>{refusal}</LibraryNotice>
    if (detail.value === null) return <Spinner label="Loading the series" />
    // A fix landed on this series; another series' page under the same screen is drawn from its own read.
    const shown = replaced !== null && replaced.id === id ? replaced : detail.value
    return (
        <div className="flex flex-col gap-4 pb-4">
            <Hero detail={shown} art="poster" actions={<MatchAdmin detail={shown} onMatched={onMatched} />} />
            <section aria-label="Seasons">
                <h2 className="px-3 text-sm font-medium">Seasons</h2>
                {seasons.value === null ? (
                    <div className="p-2">
                        <Skeleton rows={5} kind="card" />
                    </div>
                ) : seasons.value.length === 0 ? (
                    <p className="px-3 py-2 text-sm text-muted-foreground">No seasons found.</p>
                ) : (
                    <ul className="grid grid-cols-3 gap-1 p-1 sm:grid-cols-4 md:grid-cols-5 lg:grid-cols-6 xl:grid-cols-8">
                        {seasons.value.map((season) => (
                            <li key={season.id}>
                                <SeasonTile season={season} />
                            </li>
                        ))}
                    </ul>
                )}
            </section>
        </div>
    )
}

/** `/library/series/:seriesId/season/:seasonNo`: one season's episodes, in order. */
export function LibrarySeasonPage() {
    const params = useParams()
    const seriesId = idOf(params.seriesId)
    const seasonNo = idOf(params.seasonNo)
    const seasons = useAnswer(seriesId === null ? null : `seasons:${String(seriesId)}`, () =>
        library.seasons(seriesId ?? 0),
    )
    const season = seasons.value?.find((one) => one.season_no === seasonNo) ?? null
    const episodes = useAnswer(season === null ? null : `episodes:${String(season.id)}`, () =>
        library.episodes(season?.id ?? 0),
    )
    const series = useAnswer(seriesId === null ? null : `series:${String(seriesId)}`, () =>
        library.item(seriesId ?? 0),
    )

    if (seriesId === null || seasonNo === null) return <LibraryNotice>No such season.</LibraryNotice>
    const refusal = seasons.refusal ?? episodes.refusal
    if (refusal !== null) return <LibraryNotice>{refusal}</LibraryNotice>
    if (seasons.value === null) return <Spinner label="Loading the season" />
    if (season === null) return <LibraryNotice>This series has no season {seasonNo}.</LibraryNotice>

    return (
        <div className="flex flex-col gap-2 px-1 pb-4">
            <div className="flex items-center gap-2 px-2 pt-2">
                <Link
                    to={seriesHref(seriesId)}
                    aria-label="Back to the series"
                    className={cn(
                        buttonVariants({ variant: 'ghost', size: 'sm' }),
                        'min-h-finger md:min-h-0',
                    )}
                >
                    <ChevronLeft className="size-4" aria-hidden />
                </Link>
                <div className="min-w-0">
                    <p className="truncate text-xs text-muted-foreground">
                        <Link to={seriesHref(seriesId)} className="hover:underline">
                            {series.value?.title ?? 'Series'}
                        </Link>
                    </p>
                    <h1 className="truncate text-lg font-semibold">{season.title}</h1>
                </div>
                <p className="ml-auto shrink-0 text-xs text-muted-foreground">
                    {season.watched_count} of {season.episode_count} watched
                </p>
            </div>
            {episodes.value === null ? (
                <Skeleton rows={8} />
            ) : episodes.value.length === 0 ? (
                <p className="px-3 py-2 text-sm text-muted-foreground">No episodes found.</p>
            ) : (
                <ul>
                    {episodes.value.map((card) => (
                        <li key={card.id}>
                            <EpisodeRow card={card} />
                        </li>
                    ))}
                </ul>
            )}
        </div>
    )
}

/** `/library/search?q=`: what matched, grouped by what it is. */
export function LibrarySearchPage() {
    const [params] = useSearchParams()
    const query = (params.get('q') ?? '').trim()
    const found = useAnswer(query === '' ? null : `search:${query}`, () => library.search(query))
    if (query === '')
        return <LibraryNotice>Type in the box above to search movies, series and episodes.</LibraryNotice>
    if (found.refusal !== null) return <LibraryNotice>{found.refusal}</LibraryNotice>
    if (found.value === null) return <Spinner label="Searching" />
    const { movies, series, episodes } = found.value
    if (movies.length === 0 && series.length === 0 && episodes.length === 0) {
        return <LibraryNotice>Nothing in the library matches &ldquo;{query}&rdquo;.</LibraryNotice>
    }
    return (
        <div className="flex flex-col gap-4 py-2">
            <Results title="Movies" cards={movies} />
            <Results title="Series" cards={series} />
            {episodes.length > 0 && (
                <section aria-label="Episodes" className="px-1">
                    <h2 className="px-2 text-sm font-medium">Episodes</h2>
                    <ul>
                        {episodes.map((card) => (
                            <li key={card.id}>
                                <EpisodeRow card={card} showSeries />
                            </li>
                        ))}
                    </ul>
                </section>
            )}
        </div>
    )
}

function Results({ title, cards }: { title: string; cards: LibraryItemCard[] }) {
    if (cards.length === 0) return null
    return (
        <section aria-label={title}>
            <h2 className="px-3 text-sm font-medium">{title}</h2>
            <ul className="grid grid-cols-3 gap-1 p-1 sm:grid-cols-4 md:grid-cols-5 lg:grid-cols-6 xl:grid-cols-8">
                {cards.map((card) => (
                    <li key={card.id}>
                        <PosterCard card={card} />
                    </li>
                ))}
            </ul>
        </section>
    )
}
