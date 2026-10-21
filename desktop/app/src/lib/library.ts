/**
 * What the movie and series library decides, decided here.
 *
 * The screens under `/library` draw what the server's library DB says and nothing else: no file
 * is touched to decide whether something plays. So the rules that matter -- which source a Play
 * means, where it resumes, what a grid's address keeps, what a disconnected source offers instead
 * -- are plain functions over the contract's shapes, testable in Node without a page.
 */

import type {
    LibraryEpisodeCard,
    LibraryItemCard,
    LibraryItemDetail,
    LibraryScanStatus,
    LibrarySourceState,
    LibrarySourceView,
} from '@/lib/types'
import { duration } from '@/lib/format'
import { resolutionLabel } from '@/lib/video'

/** The tooltip and the accessible name of the not-connected mark, everywhere it is drawn. */
export const NOT_CONNECTED_LABEL = 'Not connected: no source is available'

/** How many cards one page of a grid asks for. The contract's default. */
export const GRID_PAGE = 60

export type GridKind = 'movies' | 'series'
export type GridSort = 'title' | 'year' | 'added'
export type GridOrder = 'asc' | 'desc'

/** What a grid is showing, which is what its address keeps. */
export interface GridView {
    sort: GridSort
    order: GridOrder
    genre: string | null
    /** Connected only. Off by default: a disconnected item is drawn with its mark, never hidden. */
    connected: boolean
}

const SORTS: ReadonlySet<string> = new Set<GridSort>(['title', 'year', 'added'])

/**
 * Which way a sort reads first.
 *
 * A title runs A to Z; a year and an added date are asked for to see what is new, so they open
 * newest first. Changing the sort takes that direction rather than keeping the last one.
 */
export function defaultOrder(sort: GridSort): GridOrder {
    return sort === 'title' ? 'asc' : 'desc'
}

/** A grid's view out of its address. Anything unknown falls back to the default. */
export function viewOf(params: URLSearchParams): GridView {
    const asked = params.get('sort') ?? ''
    const sort: GridSort = SORTS.has(asked) ? (asked as GridSort) : 'title'
    const order = params.get('order')
    const genre = params.get('genre')
    return {
        sort,
        order: order === 'asc' || order === 'desc' ? order : defaultOrder(sort),
        genre: genre === null || genre === '' ? null : genre,
        connected: params.get('connected') === '1',
    }
}

/**
 * A view as the query string of its address, defaults left out.
 *
 * `/library/movies` and `/library/movies?sort=title&order=asc` are the same screen, so the plain
 * one is what Back lands on and what a link copies.
 */
export function paramsOf(view: GridView): Record<string, string> {
    const out: Record<string, string> = {}
    if (view.sort !== 'title') out.sort = view.sort
    if (view.order !== defaultOrder(view.sort)) out.order = view.order
    if (view.genre !== null) out.genre = view.genre
    if (view.connected) out.connected = '1'
    return out
}

/** The query one page of a grid is asked for with: `GET /movies?...`, `GET /series?...`. */
export function gridQuery(view: GridView, offset: number, limit = GRID_PAGE): string {
    const query = new URLSearchParams({ sort: view.sort, order: view.order })
    if (view.genre !== null) query.set('genre', view.genre)
    if (view.connected) query.set('connected', 'true')
    query.set('offset', String(offset))
    query.set('limit', String(limit))
    return query.toString()
}

/** Where the library opens. */
export const LIBRARY_HOME = '/library'

/** The admin's folders screen. */
export const LIBRARY_FOLDERS = '/library/admin/folders'

export function gridHref(kind: GridKind, view?: GridView): string {
    const query = view === undefined ? '' : new URLSearchParams(paramsOf(view)).toString()
    return `/library/${kind}${query === '' ? '' : `?${query}`}`
}

export function seriesHref(seriesId: number): string {
    return `/library/series/${String(seriesId)}`
}

export function seasonHref(seriesId: number, seasonNo: number): string {
    return `${seriesHref(seriesId)}/season/${String(seasonNo)}`
}

/** A movie's or an episode's detail page. */
export function itemHref(itemId: number): string {
    return `/library/item/${String(itemId)}`
}

export function searchHref(query: string): string {
    const trimmed = query.trim()
    return trimmed === '' ? '/library/search' : `/library/search?q=${encodeURIComponent(trimmed)}`
}

/** The player. Without a source the server's default is what plays. */
export function libraryWatchHref(itemId: number, sourceId?: number | null): string {
    const base = `/library/watch/${String(itemId)}`
    return sourceId === undefined || sourceId === null ? base : `${base}?source=${String(sourceId)}`
}

/** An id out of a route segment, or null for anything that is not a whole positive number. */
export function idOf(segment: string | null | undefined): number | null {
    if (segment === null || segment === undefined || !/^\d+$/.test(segment)) return null
    const id = Number(segment)
    return Number.isSafeInteger(id) ? id : null
}

/** Continue watching mixes kinds; an episode is the card that carries an episode number. */
export function isEpisodeCard(card: LibraryItemCard | LibraryEpisodeCard): card is LibraryEpisodeCard {
    return 'episode_no' in card
}

/** Where a card opens: a series on its seasons, anything playable on its detail page. */
export function cardHref(card: LibraryItemCard | LibraryEpisodeCard): string {
    if (isEpisodeCard(card)) return itemHref(card.id)
    return card.kind === 'series' ? seriesHref(card.id) : itemHref(card.id)
}

/** `S01E02`, the way a season and an episode are written on every disk they are kept on. */
export function episodeCode(seasonNo: number | null, episodeNo: number | null): string {
    if (seasonNo === null || episodeNo === null) return ''
    return `S${String(seasonNo).padStart(2, '0')}E${String(episodeNo).padStart(2, '0')}`
}

/**
 * Where an artwork path is asked for at one size.
 *
 * The server names the artwork; the screen names how big it is drawn. A grid card is ~342 px
 * and a backdrop ~1280 px, and the size the server already put on the path is overridden rather
 * than doubled.
 */
export function artworkPath(path: string, size: 'grid' | 'detail'): string {
    const [base, query = ''] = path.split('?', 2)
    const params = new URLSearchParams(query)
    params.set('size', size)
    return `${base}?${params.toString()}`
}

/** How far through, 0 to 1, against what the progress itself says the length is. */
export function watchedRatio(
    progress: { position_s: number; duration_s: number | null } | null,
    fallbackDurationS: number | null = null,
): number {
    if (progress === null) return 0
    const length = progress.duration_s ?? fallbackDurationS
    if (length === null || length <= 0) return 0
    return Math.min(1, Math.max(0, progress.position_s / length))
}

/** The sources a Play can start from. */
export function connectedSources(detail: Pick<LibraryItemDetail, 'sources'>): LibrarySourceView[] {
    return detail.sources.filter((source) => source.state === 'connected')
}

/**
 * Which source a Play means.
 *
 * The one somebody picked, while it is connected; else the server's default, which is the best
 * connected one; else any connected one. Null is nothing connected, which is a disabled Play.
 */
export function chooseSource(
    detail: Pick<LibraryItemDetail, 'sources' | 'default_source_id'>,
    requested: number | null,
): LibrarySourceView | null {
    const playable = connectedSources(detail)
    return (
        playable.find((source) => source.id === requested) ??
        playable.find((source) => source.id === detail.default_source_id) ??
        playable[0] ??
        null
    )
}

/** What to offer after one source went away mid-film: another connected one, the default first. */
export function alternativeSource(
    detail: Pick<LibraryItemDetail, 'sources' | 'default_source_id'>,
    failedId: number,
): LibrarySourceView | null {
    const rest = detail.sources.filter((source) => source.id !== failedId)
    return chooseSource({ sources: rest, default_source_id: detail.default_source_id }, null)
}

/**
 * Why Play is not offered, said where the button is. Null when something can play.
 *
 * Offline and missing are different news: an offline source comes back when its volume is
 * plugged in again, a missing one has left its folder.
 */
export function playRefusal(detail: Pick<LibraryItemDetail, 'sources' | 'default_source_id'>): string | null {
    if (chooseSource(detail, null) !== null) return null
    if (detail.sources.length === 0) return 'Not connected: no file for this has been found.'
    if (detail.sources.every((source) => source.state === 'offline')) {
        return 'Not connected: the folder or volume it is on is offline.'
    }
    if (detail.sources.every((source) => source.state === 'missing')) {
        return 'Not connected: the file is no longer in its folder.'
    }
    return 'Not connected: no source is available.'
}

/** What a source's state is called beside it. */
export function sourceStateLabel(state: LibrarySourceState): string {
    switch (state) {
        case 'connected':
            return 'Connected'
        case 'missing':
            return 'Missing: the file is gone from its folder'
        case 'offline':
            return 'Offline: its folder or volume is not mounted'
    }
}

/** A source's picture and sound in one line: `1080p · hevc · aac, ac3`. */
export function sourceFormat(source: LibrarySourceView): string {
    const size =
        source.width === null || source.height === null ? null : resolutionLabel(source.width, source.height)
    const audio = source.audio_codecs.length > 0 ? source.audio_codecs.join(', ') : null
    return [size, source.video_codec, audio].filter((part): part is string => part !== null).join(' · ')
}

/** The facts line under a title: year, how long, rating. */
export function factsOf(detail: Pick<LibraryItemDetail, 'year' | 'runtime_s' | 'rating'>): string[] {
    return [
        detail.year === null ? null : String(detail.year),
        detail.runtime_s === null ? null : duration(detail.runtime_s),
        detail.rating === null ? null : `${detail.rating.toFixed(1)} / 10`,
    ].filter((fact): fact is string => fact !== null)
}

/** What the scan indicator says, or null when nothing is running. */
export function scanIndicator(scan: LibraryScanStatus | null): { label: string; ratio: number } | null {
    if (scan === null || !scan.running) return null
    const doing: Record<LibraryScanStatus['phase'], string> = {
        idle: 'Scanning',
        walking: 'Finding files',
        probing: 'Reading files',
        matching: 'Matching titles',
        artwork: 'Fetching artwork',
    }
    const counted = scan.total > 0 ? ` ${String(scan.done)} of ${String(scan.total)}` : ''
    return {
        label: `${doing[scan.phase]}${counted}`,
        ratio: scan.total > 0 ? Math.min(1, scan.done / scan.total) : 0,
    }
}
