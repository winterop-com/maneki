/**
 * The one place this app talks to a server.
 *
 * WHICH SERVER. The bundle is served by maneki itself (the browser tab, and
 * both desktop shells load it from disk and point at a server), so the base
 * URL is a fact the session carries, not a build-time constant. Same-origin
 * is the default when the page was served from a maneki instance.
 *
 * WHAT COMES BACK. The native endpoints answer FastAPI's shape: JSON on
 * success, `{detail}` on a refusal. `ApiError` carries the status and that
 * sentence, so a screen can draw the reason rather than "request failed".
 */

import { NETWORK_REFUSAL, noteRecovered, noteRefusal, statusSentence } from '@/lib/connection'
// TWO IMPORTS IN AN ORDER THAT MATTERS. `lib/session` imports this module back -- it is the one
// place that knows what a refusal means for a session -- and in a cycle the module named first
// is the one evaluated first. `lib/desktop` is named before it because `defaultBaseUrl` reads a
// constant from it while `lib/session` is still evaluating its own module body.
import { currentShell, LOCAL_SERVER } from '@/lib/desktop'
import { signOutOnAuthRefusal } from '@/lib/session'
import type {
    BookDetail,
    BookProgress,
    BookSummary,
    Capabilities,
    CollectionSummary,
    LibraryCleanup,
    LibraryEpisodeCard,
    LibraryFolderType,
    LibraryFolderView,
    LibraryHome,
    LibraryItemCard,
    LibraryItemDetail,
    LibraryMatchCandidate,
    LibraryPage,
    LibraryProgress,
    LibrarySearchResults,
    LibrarySeasonCard,
    LibraryStatus,
    VideoBrowse,
    VideoEntry,
    VideoProgress,
    VideoScanState,
    VideoSubtitleTrack,
    YouTubeChannel,
    YouTubeCounts,
    YouTubeQuality,
    YouTubeTab,
    YouTubeVideo,
} from '@/lib/types'
import { artworkPath, gridQuery, type GridKind, type GridView } from '@/lib/library'
import {
    VIDEO_MOUNT,
    hlsPath,
    posterPath,
    streamPath,
    subtitleKey,
    subtitlePath,
    thumbnailPath,
} from '@/lib/video'

/** A server's answer that was not a success. */
export class ApiError extends Error {
    readonly status: number

    constructor(status: number, message: string) {
        super(message)
        this.name = 'ApiError'
        this.status = status
    }
}

/** Where the app is pointed, and who it is signed in as. */
export interface Session {
    baseUrl: string
    username?: string
    token?: string
}

let session: Session = { baseUrl: '' }

/** Point the client at a server. */
export function setSession(next: Session): void {
    session = next
}

export function currentSession(): Session {
    return session
}

/**
 * The server to talk to before anybody has said which.
 *
 * A BROWSER TAB WAS SERVED THIS BUNDLE BY A MANEKI, so its own origin is the answer. A shell
 * loaded the bundle off disk and its origin is the shell's own: Tauri serves it from
 * `http://tauri.localhost`, which is a real origin over a real protocol and no server at all --
 * left as the default it arrived prefilled on the door and named in the connection banner as
 * if it were one. What a shell can honestly guess at is the address `maneki serve` listens on.
 */
export function defaultBaseUrl(): string {
    if (typeof window === 'undefined') return ''
    if (currentShell() !== 'browser') return LOCAL_SERVER
    const { origin, protocol } = window.location
    // A file opened in a tab has no server behind its origin either.
    return protocol === 'file:' ? '' : origin
}

/** An absolute URL for a path under the current server. */
/**
 * A position as it is worth writing down: to a tenth of a second.
 *
 * The element's clock is a double, and 12.805374999999998 stored for a place in a book is
 * fourteen characters saying nothing the tenth does not.
 */
export function tenths(seconds: number): number {
    return Math.round(seconds * 10) / 10
}

export function url(path: string): string {
    if (!path.startsWith('/')) throw new Error(`path must start with a slash: ${path}`)
    return `${session.baseUrl}${path}`
}

/**
 * The same URL, with the token on it, for the addresses this app hands to the browser.
 *
 * EVERY OTHER CALL SENDS THE TOKEN AS A HEADER, AND THESE CANNOT. A `<video src>`, an `<img
 * src>`, a `<track src>`, an `<audio src>` and an `EventSource` are fetched by the browser
 * itself out of an address, and there is nowhere in an address to put a header -- so against a
 * server started with `--auth` every poster, stream, subtitle and stats frame would answer 401
 * while the library around them listed perfectly well.
 *
 * The server takes the same token as `?token=` on exactly those routes and validates it exactly
 * as it validates the header. A server that wants no sign-in hands back the plain URL, because
 * there is no token to put on it.
 */
export function mediaUrl(path: string): string {
    const absolute = url(path)
    if (!session.token) return absolute
    const separator = absolute.includes('?') ? '&' : '?'
    return `${absolute}${separator}token=${encodeURIComponent(session.token)}`
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
    const headers = new Headers(init?.headers)
    headers.set('accept', 'application/json')
    if (session.token) headers.set('authorization', `Bearer ${session.token}`)
    let response: Response
    try {
        response = await fetch(url(path), { ...init, headers })
    } catch {
        // THE ONE PLACE THIS APP LEARNS THE WIRE IS DOWN. A status is the server answering and
        // belongs to whoever asked; nothing coming back at all is everybody's, and that is the
        // banner `lib/connection` raises across the shell.
        const refusal = new ApiError(0, NETWORK_REFUSAL)
        noteRefusal(refusal)
        throw refusal
    }
    // Any answer is proof the server is there, a refusal included.
    noteRecovered()
    if (!response.ok) {
        const refusal = new ApiError(response.status, await refusalOf(response))
        // A BEARER TOKEN EXPIRES WHILE THE APP IS STANDING. The server ages one out after a
        // day, and the only call the session makes on its way up is the unauthenticated
        // `/capabilities` -- so a token that died overnight leaves a session that looks ready
        // behind every screen refusing to load. The server saying we are not allowed in is the
        // same sentence here as it is there: what is kept is no longer good, and the door is
        // the only honest screen. The Subsonic pair is untouched, because it does not expire.
        if (session.token !== undefined && (refusal.status === 401 || refusal.status === 403)) {
            signOutOnAuthRefusal(refusal.message)
        }
        throw refusal
    }
    if (response.status === 204) return undefined as T
    return (await response.json()) as T
}

async function refusalOf(response: Response): Promise<string> {
    try {
        const body = (await response.json()) as { detail?: unknown }
        if (typeof body.detail === 'string') return body.detail
        // A request the server's own validation turned down: a list of what was wrong with it.
        if (Array.isArray(body.detail)) {
            const said = body.detail
                .map((one: unknown) =>
                    typeof one === 'object' && one !== null && 'msg' in one && typeof one.msg === 'string'
                        ? one.msg
                        : null,
                )
                .filter((msg): msg is string => msg !== null)
            if (said.length > 0) return said.join('; ')
        }
    } catch {
        // A refusal that is not JSON still has a status, which is what the caller shows.
    }
    return statusSentence(response.status)
}

async function send<T>(path: string, method: string, body?: unknown, keepalive = false): Promise<T> {
    return request<T>(path, {
        method,
        keepalive,
        headers: body === undefined ? undefined : { 'content-type': 'application/json' },
        body: body === undefined ? undefined : JSON.stringify(body),
    })
}

/** What this server has: which libraries, and whether it wants a sign-in. */
export function capabilities(): Promise<Capabilities> {
    return request<Capabilities>('/capabilities')
}

/**
 * Ask an address whether a maneki server is answering there, and take no for an answer.
 *
 * THIS IS A QUESTION, NOT A REQUEST, which is why it goes around `request` rather than through
 * it. Nothing being at an address is the expected answer half the time -- the door asks the
 * same question of two addresses and at most one of them is a server -- so it never raises the
 * connection banner, never throws, and never touches the session. A probe that reported "lost
 * connection to the server" for every address that turned out not to be one would be a banner
 * over the sign-in screen the first time anybody opened the app in a shell.
 *
 * `cache: 'no-store'` because what is being asked is whether something is listening right now,
 * and a cached yes from an earlier session is exactly the wrong answer.
 */
export async function probe(origin: string): Promise<Capabilities | null> {
    try {
        const response = await fetch(`${origin}/capabilities`, { cache: 'no-store' })
        if (!response.ok) return null
        const answered = (await response.json()) as Partial<Capabilities>
        // Another server may well answer `/capabilities` with something of its own, so the
        // name is checked: what the door is looking for is a maneki, not a 200.
        return answered.server === 'maneki' ? (answered as Capabilities) : null
    } catch {
        return null
    }
}

/** Trade a username and password for a bearer token. */
export function signIn(
    username: string,
    password: string,
): Promise<{ token: string; username: string; admin?: boolean }> {
    return send('/auth/login', 'POST', { username, password })
}

export const books = {
    list: (): Promise<BookSummary[]> => request('/books/api/books'),
    /** Every collection, with its groups and how many of each this account finished. */
    collections: (): Promise<CollectionSummary[]> => request('/books/api/collections'),
    /** One group's items, by title. A null group is the items outside any. */
    items: (collection: string, group: string | null): Promise<BookSummary[]> =>
        request(`/books/api/books?${new URLSearchParams({ collection, group: group ?? '' }).toString()}`),
    detail: (id: string): Promise<BookDetail> => request(`/books/api/books/${id}`),
    /** Record where the listener is, in seconds on the book's own timeline. */
    saveProgress: (id: string, positionS: number, finished?: boolean): Promise<BookProgress> =>
        // Keepalive: the save made as the page goes is the one that matters most, and WebKit
        // cancels an ordinary request when the tab closes or reloads.
        send(`/books/api/books/${id}/progress`, 'PUT', { position_s: tenths(positionS), finished }, true),
    clearProgress: (id: string): Promise<void> => send(`/books/api/books/${id}/progress`, 'DELETE'),
    /** Where this account last was in the book, and when the server was told. */
    progress: (id: string): Promise<BookProgress> => request(`/books/api/books/${id}/progress`),
    /** Whether the server is still reading the books folder, and how many it has so far. */
    scanStatus: (): Promise<{ scanning: boolean; books: number }> => request('/books/api/scan'),
    /**
     * The book's cover, at the size it will be drawn.
     *
     * A shelf draws two hundred of these at once. At full resolution that is tens of megabytes
     * over the wire and two hundred full-size JPEG decodes, which is felt as a window that
     * stops answering the pointer -- so a card asks for a card-sized image and only the book's
     * own screen asks for a large one.
     */
    coverUrl: (id: string, size?: number): string =>
        mediaUrl(`/books/api/books/${id}/cover${size === undefined ? '' : `?size=${String(size)}`}`),
    /** The stream URL of one file. `file.url` is relative to the books mount. */
    fileUrl: (path: string): string => mediaUrl(`/books/${path}`),
}

/** `?refresh=1` when a reader asked for it, which is what busts the server's listing cache. */
function refreshQuery(refresh: boolean | undefined, separator = '?'): string {
    return refresh === true ? `${separator}refresh=1` : ''
}

/**
 * The YouTube half of the video API.
 *
 * SUBSCRIPTIONS ARE THE SERVER'S. A channel is resolved and persisted per account by yt-dlp
 * behind these endpoints, and a video plays through the same HLS pipeline a local file does --
 * so nothing in this client ever talks to YouTube except for a thumbnail, which is a URL
 * derived from the video id and needs no round trip through maneki at all.
 */
export const youtube = {
    /** The account's channels, each with the identity and avatar the last listing found. */
    channels: (refresh?: boolean): Promise<YouTubeChannel[]> =>
        request(`${videoMount}/youtube/channels${refreshQuery(refresh)}`),
    /** Subscribe. `url` must name a YouTube host, or the server refuses it with a 422. */
    addChannel: (channelUrl: string): Promise<YouTubeChannel> =>
        send(`${videoMount}/youtube/channels`, 'POST', { url: channelUrl }),
    /** Unsubscribe. Idempotent, so a second press is not a refusal. */
    removeChannel: (channelId: string): Promise<{ removed: string }> =>
        send(`${videoMount}/youtube/channels/${encodeURIComponent(channelId)}`, 'DELETE'),
    /** How many items the channel has on each tab, capped. Three listings, so it is slow. */
    counts: (channelId: string, refresh?: boolean): Promise<YouTubeCounts> =>
        request(
            `${videoMount}/youtube/channels/${encodeURIComponent(channelId)}/counts${refreshQuery(refresh)}`,
        ),
    /** One tab's recent items. A channel with no such tab answers with an empty list. */
    videos: (channelId: string, tab: YouTubeTab, refresh?: boolean): Promise<YouTubeVideo[]> =>
        request(
            `${videoMount}/youtube/channels/${encodeURIComponent(channelId)}/videos?tab=${tab}` +
                refreshQuery(refresh, '&'),
        ),
    /** One video's title and length, which is what a deep link into the player has to ask for. */
    video: (videoId: string): Promise<YouTubeVideo> =>
        request(`${videoMount}/youtube/videos/${encodeURIComponent(videoId)}`),
    /** The heights this server offers and the one it uses when asked for none. */
    quality: (): Promise<YouTubeQuality> => request(`${videoMount}/youtube/quality`),
    /** The HLS manifest, capped at `height` when one was chosen and at the server's when not. */
    hlsUrl: (videoId: string, height?: number): string =>
        mediaUrl(
            `${videoMount}/youtube/videos/${encodeURIComponent(videoId)}/hls/index.m3u8` +
                (height !== undefined && height > 0 ? `?h=${String(height)}` : ''),
        ),
    /**
     * A thumbnail, straight from YouTube's CDN.
     *
     * Derivable from the id, so it costs no round trip through maneki and no ffmpeg: a grid of
     * sixty of them is sixty requests the server never sees. `poster` is the larger one the
     * player shows before the first frame arrives.
     */
    thumbUrl: (videoId: string): string =>
        `https://i.ytimg.com/vi/${encodeURIComponent(videoId)}/hqdefault.jpg`,
    posterUrl: (videoId: string): string =>
        `https://i.ytimg.com/vi/${encodeURIComponent(videoId)}/maxresdefault.jpg`,
}

/**
 * Where the video API answers, which this instance states rather than this bundle assuming.
 *
 * `/capabilities` carries the mount, so a server that moved it is followed on the next connect
 * instead of on the next release. Until it has answered, the default is what maneki mounts.
 */
let videoMount = VIDEO_MOUNT

export function setVideoMount(mount: string | null | undefined): void {
    videoMount = mount ?? VIDEO_MOUNT
}

export const video = {
    /** Everything under the library root, flat. The folder browser reads `browse` instead. */
    list: (): Promise<VideoEntry[]> => request(`${videoMount}/videos`),
    /** One video by id, for a link somebody was sent rather than a folder they walked into. */
    detail: (id: string): Promise<VideoEntry> => request(`${videoMount}/videos/${encodeURIComponent(id)}`),
    /** One folder's immediate children. The empty path is the library root. */
    browse: (path = ''): Promise<VideoBrowse> =>
        request(`${videoMount}/browse${path === '' ? '' : `?path=${encodeURIComponent(path)}`}`),
    /** Filename search across the whole library. The server caps what it answers with. */
    search: (query: string): Promise<VideoEntry[]> => {
        const trimmed = query.trim()
        if (trimmed === '') return Promise.resolve([])
        return request(`${videoMount}/search?q=${encodeURIComponent(trimmed)}`)
    },
    /** What the server is doing to the library, which a cold start is mostly made of. */
    scanStatus: (): Promise<VideoScanState> => request(`${videoMount}/scan_status`),
    /**
     * Ask for the library to be read again.
     *
     * Fire and forget: the walk takes as long as the library is big, so the server answers at
     * once with where it is and the screen watches `scanStatus` from there.
     */
    scan: (): Promise<{ started: boolean; status: VideoScanState }> => send(`${videoMount}/scan`, 'POST'),
    /** Which ids have a still frame and which have a contact sheet, right now. */
    thumbnailsReady: (): Promise<{ ready: string[]; posters_ready: string[] }> =>
        request(`${videoMount}/thumbnails/ready`),
    /** Every subtitle track a file offers, sidecars and embedded streams alike. */
    subtitles: (id: string): Promise<VideoSubtitleTrack[]> =>
        request(`${videoMount}/videos/${encodeURIComponent(id)}/subtitles`),
    /** Where this account stopped in one video. A video never started reads as 0. */
    readProgress: (id: string): Promise<VideoProgress> =>
        request(`${videoMount}/videos/${encodeURIComponent(id)}/progress`),
    /**
     * Record where the viewer is, in seconds into the file.
     *
     * Safe on a timer: the server holds one row per video and writes it in place. `finished`
     * left out lets the server decide from the tail, which is what a position report means; the
     * end of playback says so outright.
     */
    saveProgress: (id: string, positionS: number, finished?: boolean): Promise<VideoProgress> =>
        // Keepalive, as a book's: the save on `pagehide` is cancelled otherwise.
        send(
            `${videoMount}/videos/${encodeURIComponent(id)}/progress`,
            'PUT',
            { position_s: tenths(positionS), finished },
            true,
        ),
    /** Every video this account has started. One request fills a folder with resume points. */
    progress: (): Promise<VideoProgress[]> => request(`${videoMount}/progress`),
    /**
     * Drop whatever the server is still transcoding ahead of this video.
     *
     * Called when a player goes. Segments are transcoded speculatively either side of the last
     * one asked for, and each completion starts the next -- so without this the machine keeps
     * encoding a film nobody is watching for as long as it takes to reach the end of it.
     * Best effort: a server that has already gone is not a failure worth reporting.
     */
    cancelSession: (id: string): void => {
        try {
            void fetch(url(`${videoMount}/videos/${encodeURIComponent(id)}/session`), {
                method: 'DELETE',
                // The call is made while a component is coming down, and often while the tab
                // is closing with it, which is exactly the request a browser drops.
                keepalive: true,
                headers: session.token ? { authorization: `Bearer ${session.token}` } : undefined,
            })
        } catch {
            // Nothing on this side is improved by knowing the cancel did not land.
        }
    },
    /** The live transcode stats, which arrive as server-sent events rather than as an answer. */
    statsStreamUrl: (): string => mediaUrl(`${videoMount}/stats/stream`),
    /** The HLS manifest, which is what the player is pointed at whatever the container is. */
    hlsUrl: (id: string): string => mediaUrl(hlsPath(videoMount, id)),
    /** The file's own bytes, ranges and all. */
    streamUrl: (id: string): string => mediaUrl(streamPath(videoMount, id)),
    thumbnailUrl: (id: string, token?: number): string => mediaUrl(thumbnailPath(videoMount, id, token)),
    posterUrl: (id: string, token?: number): string => mediaUrl(posterPath(videoMount, id, token)),
    subtitleUrl: (id: string, trackId: string): string => mediaUrl(subtitlePath(videoMount, id, trackId)),
}

/** What a progress report for a library item carries. */
export interface LibraryPlace {
    position_s: number
    duration_s: number | null
    source_id: number
    /** Said only at the end of playback; left out, the server decides from the tail. */
    finished?: boolean
}

/**
 * The movie and series library, under the video mount: `/video/api/library/*`.
 *
 * Ids are the library DB's integers. Artwork, HLS and subtitle addresses are handed to the browser
 * and so carry the token the same way the folder browser's poster and stream addresses do.
 */
export const library = {
    status: (): Promise<LibraryStatus> => request(`${videoMount}/library/status`),
    home: (): Promise<LibraryHome> => request(`${videoMount}/library/home`),
    /** One page of the movies or the series grid. */
    grid: (kind: GridKind, view: GridView, offset: number): Promise<LibraryPage<LibraryItemCard>> =>
        request(`${videoMount}/library/${kind}?${gridQuery(view, offset)}`),
    genres: (kind: 'movie' | 'series'): Promise<string[]> =>
        request(`${videoMount}/library/genres?kind=${kind}`),
    item: (id: number): Promise<LibraryItemDetail> => request(`${videoMount}/library/items/${String(id)}`),
    seasons: (seriesId: number): Promise<LibrarySeasonCard[]> =>
        request(`${videoMount}/library/series/${String(seriesId)}/seasons`),
    episodes: (seasonId: number): Promise<LibraryEpisodeCard[]> =>
        request(`${videoMount}/library/seasons/${String(seasonId)}/episodes`),
    search: (query: string): Promise<LibrarySearchResults> =>
        request(`${videoMount}/library/search?q=${encodeURIComponent(query.trim())}&limit=20`),
    /** Where this account stopped. Never started reads as position 0, not as a refusal. */
    readProgress: (id: number): Promise<LibraryProgress> =>
        request(`${videoMount}/library/items/${String(id)}/progress`),
    /** Keepalive, as the folder browser's: the save on `pagehide` is cancelled otherwise. */
    saveProgress: (id: number, place: LibraryPlace): Promise<LibraryProgress> =>
        send(
            `${videoMount}/library/items/${String(id)}/progress`,
            'PUT',
            {
                position_s: tenths(place.position_s),
                duration_s: place.duration_s === null ? null : tenths(place.duration_s),
                source_id: place.source_id,
                finished: place.finished,
            },
            true,
        ),
    /**
     * Drop whatever the server is still transcoding ahead of this source; the folder browser's
     * `video.cancelSession`, and best effort for the same reasons.
     */
    cancelSession: (sourceId: number): void => {
        try {
            void fetch(url(`${videoMount}/library/sources/${String(sourceId)}/session`), {
                method: 'DELETE',
                keepalive: true,
                headers: session.token ? { authorization: `Bearer ${session.token}` } : undefined,
            }).catch(() => undefined)
        } catch {
            // Nothing on this side is improved by knowing the cancel did not land.
        }
    },
    subtitles: (sourceId: number): Promise<VideoSubtitleTrack[]> =>
        request(`${videoMount}/library/sources/${String(sourceId)}/subtitles`),
    hlsUrl: (sourceId: number): string =>
        mediaUrl(`${videoMount}/library/sources/${String(sourceId)}/hls/index.m3u8`),
    subtitleUrl: (sourceId: number, trackId: string): string =>
        mediaUrl(
            `${videoMount}/library/sources/${String(sourceId)}/subtitles/${encodeURIComponent(subtitleKey(trackId))}`,
        ),
    /** An artwork path the server answered with, as an address at the size it is drawn. */
    artworkUrl: (path: string, size: 'grid' | 'detail'): string => mediaUrl(artworkPath(path, size)),
    /**
     * The status the manifest answers with right now, or 0 when nothing answered.
     *
     * The player says only that playback failed; whether that is the server's 409 for a source
     * that went away, which has an answer (another source), is asked here.
     */
    manifestStatus: async (sourceId: number): Promise<number> => {
        try {
            const response = await fetch(
                url(`${videoMount}/library/sources/${String(sourceId)}/hls/index.m3u8`),
                { headers: session.token ? { authorization: `Bearer ${session.token}` } : undefined },
            )
            return response.status
        } catch {
            return 0
        }
    },

    // Admin only. The server refuses everybody else; the screens do not offer these to them.

    /** Read every folder again. False when a scan was already running, which is then the one. */
    scan: (): Promise<{ started: boolean }> => send(`${videoMount}/library/scan`, 'POST'),
    /** What a provider calls titles like this one. */
    matchSearch: (
        kind: 'movie' | 'series',
        query: string,
        year: number | null,
    ): Promise<LibraryMatchCandidate[]> => {
        const params = new URLSearchParams({ kind, q: query.trim() })
        if (year !== null) params.set('year', String(year))
        return request(`${videoMount}/library/match/search?${params.toString()}`)
    },
    /** Match an item by hand. The answer may be another item: one that already had that title. */
    match: (
        itemId: number,
        candidate: Pick<LibraryMatchCandidate, 'provider' | 'provider_id'>,
    ): Promise<LibraryItemDetail> =>
        send(`${videoMount}/library/items/${String(itemId)}/match`, 'POST', {
            provider: candidate.provider,
            provider_id: candidate.provider_id,
        }),
    unmatch: (itemId: number): Promise<LibraryItemDetail> =>
        send(`${videoMount}/library/items/${String(itemId)}/match`, 'DELETE'),
    folders: (): Promise<LibraryFolderView[]> => request(`${videoMount}/library/folders`),
    addFolder: (path: string, type: LibraryFolderType): Promise<LibraryFolderView> =>
        send(`${videoMount}/library/folders`, 'POST', { path: path.trim(), type }),
    setFolderType: (folderId: number, type: LibraryFolderType): Promise<LibraryFolderView> =>
        send(`${videoMount}/library/folders/${String(folderId)}`, 'PATCH', { type }),
    removeFolder: (folderId: number): Promise<void> =>
        send(`${videoMount}/library/folders/${String(folderId)}`, 'DELETE'),
    /** Sources gone from their disks, and the items left with none. A dry run only counts them. */
    removeMissing: (dryRun: boolean): Promise<LibraryCleanup> =>
        send(`${videoMount}/library/cleanup/missing?dry_run=${String(dryRun)}`, 'POST'),
}
