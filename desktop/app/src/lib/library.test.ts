/**
 * The movie and series library against a stubbed server: what a grid asks for, which source a Play
 * means, where the player opens, and what a source that went away mid-film offers instead.
 *
 * The screens are drawn to markup where what matters is on the page itself -- the not-connected
 * mark on a card, a Play that is a link to the right source or a disabled button with its reason.
 */

import { createElement, type ReactElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'

import { PosterCard } from '@/components/library/Cards'
import { library, setSession } from '@/lib/api'
import { gridQuery, NOT_CONNECTED_LABEL, paramsOf, viewOf } from '@/lib/library'
import { diagnoseFailure, openPlayback } from '@/lib/library-playback'
import type { LibraryItemCard, LibraryItemDetail, LibrarySourceView } from '@/lib/types'
import { ItemDetail } from '@/pages/LibraryItem'

const BASE = 'https://box.local'

function card(has: Partial<LibraryItemCard> = {}): LibraryItemCard {
    return {
        id: 7,
        kind: 'movie',
        title: 'Heat',
        year: 1995,
        poster_url: '/video/api/library/artwork/p7',
        connected: true,
        added_at: 1_700_000_000,
        progress: null,
        ...has,
    }
}

function source(id: number, has: Partial<LibrarySourceView> = {}): LibrarySourceView {
    return {
        id,
        state: 'connected',
        is_default: false,
        folder_name: 'Movies',
        file_name: `Heat.1995.${String(id)}.mkv`,
        width: 1920,
        height: 1080,
        video_codec: 'h264',
        audio_codecs: ['aac'],
        bitrate: 8_000_000,
        size: 8_000_000_000,
        duration_s: 10_200,
        ...has,
    }
}

function detail(has: Partial<LibraryItemDetail> = {}): LibraryItemDetail {
    return {
        id: 7,
        kind: 'movie',
        title: 'Heat',
        original_title: null,
        year: 1995,
        overview: 'A heist.',
        genres: ['Crime'],
        rating: 8.3,
        runtime_s: 10_200,
        poster_url: null,
        backdrop_url: null,
        still_url: null,
        tmdb_id: 949,
        tvdb_id: null,
        imdb_id: null,
        match_state: 'matched',
        connected: true,
        added_at: 1_700_000_000,
        progress: null,
        credits: [],
        sources: [source(11), source(12, { is_default: true })],
        default_source_id: 12,
        series: null,
        season: null,
        season_no: null,
        episode_no: null,
        air_date: null,
        next_episode: null,
        ...has,
    }
}

function json(body: unknown, status = 200): Response {
    return new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })
}

/** A server that answers by path, and the addresses it was asked for, in order. */
function serve(routes: Record<string, () => Response>): string[] {
    const asked: string[] = []
    vi.stubGlobal(
        'fetch',
        vi.fn(async (input: string | URL | Request) => {
            const address = new URL(String(input))
            asked.push(`${address.pathname}${address.search}`)
            const answer = routes[address.pathname]
            return answer === undefined ? json({ detail: 'Not Found' }, 404) : answer()
        }),
    )
    return asked
}

function draw(element: ReactElement): string {
    return renderToStaticMarkup(createElement(MemoryRouter, null, element))
}

beforeEach(() => {
    setSession({ baseUrl: BASE })
})

afterEach(() => {
    vi.unstubAllGlobals()
    setSession({ baseUrl: '' })
})

describe('the movies grid', () => {
    test('asks the server for the sort, the order, the genre and connected only', async () => {
        const asked = serve({
            '/video/api/library/movies': () => json({ items: [], total: 0, offset: 60, limit: 60 }),
        })
        const view = viewOf(new URLSearchParams('sort=year&genre=Science+Fiction&connected=1'))
        await library.grid('movies', view, 60)
        const query = new URL(`${BASE}${asked[0]}`).searchParams
        expect(Object.fromEntries(query)).toEqual({
            sort: 'year',
            order: 'desc',
            genre: 'Science Fiction',
            connected: 'true',
            offset: '60',
            limit: '60',
        })
    })

    test('leaves the filters out when none is set, rather than filtering on empty', () => {
        const query = new URLSearchParams(gridQuery(viewOf(new URLSearchParams()), 0))
        expect(query.has('genre')).toBe(false)
        expect(query.has('connected')).toBe(false)
        expect(query.get('sort')).toBe('title')
        expect(query.get('order')).toBe('asc')
    })

    test('keeps its view in the address, so Back reopens the same sort and filter', () => {
        const view = { sort: 'added', order: 'asc', genre: 'Drama', connected: true } as const
        expect(viewOf(new URLSearchParams(paramsOf(view)))).toEqual(view)
        // The default view is the bare address.
        expect(paramsOf(viewOf(new URLSearchParams()))).toEqual({})
    })

    test('draws a disconnected card with the not-connected mark, and a connected one without', () => {
        const off = draw(createElement(PosterCard, { card: card({ connected: false }) }))
        expect(off).toContain(`aria-label="${NOT_CONNECTED_LABEL}"`)
        expect(off).toContain(`title="${NOT_CONNECTED_LABEL}"`)
        const on = draw(createElement(PosterCard, { card: card() }))
        expect(on).not.toContain(NOT_CONNECTED_LABEL)
    })
})

describe('the detail page', () => {
    test("plays the server's default source when nobody picked another", () => {
        const page = draw(createElement(ItemDetail, { detail: detail(), picked: null, onPick: () => {} }))
        expect(page).toContain('href="/library/watch/7?source=12"')
    })

    test('plays the picked source while it is connected, and the default once it is not', () => {
        const picked = draw(createElement(ItemDetail, { detail: detail(), picked: 11, onPick: () => {} }))
        expect(picked).toContain('href="/library/watch/7?source=11"')
        const gone = detail({ sources: [source(11, { state: 'missing' }), source(12, { is_default: true })] })
        const fallen = draw(createElement(ItemDetail, { detail: gone, picked: 11, onPick: () => {} }))
        expect(fallen).toContain('href="/library/watch/7?source=12"')
    })

    test('disables Play and says why when nothing is connected, and still shows what it is', () => {
        const offline = detail({
            connected: false,
            default_source_id: null,
            sources: [source(11, { state: 'offline' }), source(12, { state: 'offline' })],
        })
        const page = draw(createElement(ItemDetail, { detail: offline, picked: null, onPick: () => {} }))
        expect(page).not.toContain('/library/watch/')
        expect(page).toMatch(
            /<button[^>]*disabled[^>]*aria-describedby="play-refusal"|<button[^>]*aria-describedby="play-refusal"[^>]*disabled/,
        )
        expect(page).toContain('Not connected: the folder or volume it is on is offline.')
        expect(page).toContain('A heist.')
        expect(page).toContain('Heat.1995.11.mkv')
    })

    test('offers Resume from where this account stopped', () => {
        const started = detail({
            progress: { position_s: 3_725, duration_s: 10_200, finished: false, updated_at: 1 },
        })
        const page = draw(createElement(ItemDetail, { detail: started, picked: null, onPick: () => {} }))
        expect(page).toContain('Resume from 1:02:05')
    })
})

describe('the library player', () => {
    test('opens on the requested source at the position the server saved', async () => {
        serve({
            '/video/api/library/items/7': () => json(detail()),
            '/video/api/library/items/7/progress': () =>
                json({ position_s: 1_234.5, duration_s: 10_200, finished: false, updated_at: 1 }),
        })
        const opened = await openPlayback(7, 11)
        expect(opened.source?.id).toBe(11)
        expect(opened.resumeS).toBe(1_234.5)
    })

    test('opens at the top of something finished, and on the default without a request', async () => {
        serve({
            '/video/api/library/items/7': () => json(detail()),
            '/video/api/library/items/7/progress': () =>
                json({ position_s: 10_190, duration_s: 10_200, finished: true, updated_at: 1 }),
        })
        const opened = await openPlayback(7, null)
        expect(opened.source?.id).toBe(12)
        expect(opened.resumeS).toBe(0)
    })

    test('reads a 409 from the manifest as a disconnected source and offers the other copy', async () => {
        const asked = serve({
            '/video/api/library/sources/12/hls/index.m3u8': () => json({ detail: 'not connected' }, 409),
            // Read again after the failure: the server's on-play check has marked 12 missing.
            '/video/api/library/items/7': () =>
                json(
                    detail({
                        sources: [source(12, { state: 'missing', is_default: true }), source(11)],
                        default_source_id: 11,
                    }),
                ),
        })
        const failure = await diagnoseFailure(7, 12)
        expect(failure.kind).toBe('disconnected')
        expect(failure.kind === 'disconnected' && failure.alternative?.id).toBe(11)
        expect(asked).toEqual(['/video/api/library/sources/12/hls/index.m3u8', '/video/api/library/items/7'])
    })

    test('says disconnected with nothing to offer when no other copy is connected', async () => {
        serve({
            '/video/api/library/sources/12/hls/index.m3u8': () => json({ detail: 'not connected' }, 409),
            '/video/api/library/items/7': () =>
                json(
                    detail({
                        sources: [source(12, { state: 'missing' }), source(11, { state: 'offline' })],
                        default_source_id: null,
                    }),
                ),
        })
        expect(await diagnoseFailure(7, 12)).toMatchObject({ kind: 'disconnected', alternative: null })
    })

    test('leaves any other failure to the player, without reading the item again', async () => {
        const asked = serve({
            '/video/api/library/sources/12/hls/index.m3u8': () => new Response('#EXTM3U\n', { status: 200 }),
        })
        expect(await diagnoseFailure(7, 12)).toEqual({ kind: 'other' })
        expect(asked).toHaveLength(1)
    })

    test('reports progress with the position, the length and the source it was watched from', async () => {
        let body: unknown = null
        vi.stubGlobal(
            'fetch',
            vi.fn(async (_input: string, init?: RequestInit) => {
                body = JSON.parse(String(init?.body))
                return json({ position_s: 61.2, duration_s: 10_200, finished: false, updated_at: 2 })
            }),
        )
        await library.saveProgress(7, { position_s: 61.234, duration_s: 10_200, source_id: 11 })
        expect(body).toEqual({ position_s: 61.2, duration_s: 10_200, source_id: 11 })
    })
})
