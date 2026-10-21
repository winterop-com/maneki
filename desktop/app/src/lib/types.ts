/** The shapes the server sends. Mirrors the pydantic models in `maneki.books.serve`. */

export interface Capabilities {
    server: string
    version: string
    audio: boolean
    video: boolean
    youtube: boolean
    radio: boolean
    books: boolean
    /**
     * Whether `[[library.folders]]` names at least one folder. Absent on servers from before the
     * movie and series library, which is read as false: no Library entry on a server without one.
     */
    library?: boolean
    auth_required: boolean
    endpoints: {
        audio_subsonic: string | null
        video_api: string | null
        books_api: string | null
        auth_login: string
    }
}

export interface BookSummary {
    id: string
    title: string
    author: string
    narrator: string | null
    year: string | null
    series: string | null
    series_position: string | null
    duration_s: number
    chapters: number
    has_cover: boolean
    /** Where this account stopped, in seconds on the book's timeline. */
    position_s: number
    finished: boolean
    /** Set for an item of a collection (a Blinkist library), with the group it sits in. */
    collection?: string | null
    group?: string | null
}

/** One group of a collection; `name` is null for the items outside any group. */
export interface GroupSummary {
    name: string | null
    items: number
    finished: number
    duration_s: number
}

/** A collection of short recordings kept off the books shelf, and its groups. */
export interface CollectionSummary {
    name: string
    items: number
    finished: number
    groups: GroupSummary[]
}

export interface Chapter {
    title: string
    start_s: number
    end_s: number
}

export interface BookFile {
    index: number
    duration_s: number
    /** Where this file starts on the book's timeline. */
    offset_s: number
    size_bytes: number
    /** Relative to the books mount; `api.books.fileUrl` makes it absolute. */
    url: string
}

export interface BookDetail extends BookSummary {
    description: string | null
    asin: string | null
    chapter_source: 'file' | 'catalog' | 'files' | 'none'
    chapter_list: Chapter[]
    files: BookFile[]
}

export interface BookProgress {
    book_id: string
    position_s: number
    finished: boolean
    updated_at: number
}

/**
 * What a channel's item is: which tab it came from, said as a word.
 *
 * `live` covers a broadcast that has finished as well as one still running -- the tab holds
 * both -- so `is_live` on the item is what says whether it is on air now.
 */
export type YouTubeKind = 'video' | 'short' | 'live'

/** Which of a channel's three tabs a listing is asked for, spelled as the wire spells it. */
export type YouTubeTab = 'videos' | 'shorts' | 'streams'

/** One subscribed channel. `id` is the stable `UC...` the rest of the API is addressed by. */
export interface YouTubeChannel {
    id: string
    title: string
    url: string
    handle: string | null
    thumbnail_url: string | null
}

/** One item in a channel listing. Flat extraction, so there are no stream URLs on it. */
export interface YouTubeVideo {
    id: string
    title: string
    duration_s: number | null
    thumbnail_url: string
    kind: YouTubeKind
    is_live: boolean
    upload_date: string | null
}

/**
 * How many items a channel has on each tab.
 *
 * The numbers are the size of a capped listing, so `*_capped` says the channel has at least
 * that many rather than exactly that many. A true total costs a full extraction.
 */
export interface YouTubeCounts {
    videos: number
    shorts: number
    live: number
    videos_capped: boolean
    shorts_capped: boolean
    live_capped: boolean
}

/** The heights this server will transcode a YouTube video down to, and the one it picks itself. */
export interface YouTubeQuality {
    heights: number[]
    default: number
}

/**
 * The video library's shapes. Mirrors the pydantic models in `maneki.video.serve`.
 *
 * A VIDEO IS ADDRESSED BY AN ID AND READ BY A PATH. `id` is the server's own handle for where
 * the file sits and is what every endpoint takes; `rel_path` is where it sits under the library
 * root, which is what a breadcrumb and a folder listing are made of. Neither stands in for the
 * other, so both are carried on every row.
 */

export interface SubtitleSummary {
    lang: string
    /** `srt` or `vtt`, as the sidecar beside the file was written. */
    format: string
}

export interface VideoEntry {
    id: string
    /** The file's name without its extension, which is what a row is headed by. */
    name: string
    size_bytes: number
    /** Under the library root, POSIX separators: `Star Trek/TNG/S01/Encounter at Farpoint.mkv`. */
    rel_path: string
    /** Null until the server has probed the file. */
    duration_s: number | null
    subtitles: SubtitleSummary[]
}

export interface VideoFolder {
    name: string
    rel_path: string
    /** Videos in this folder and in every folder under it. */
    video_count: number
}

export interface VideoBrowse {
    /** The folder this answer is about; the empty string is the library root. */
    rel_path: string
    /** That path split into segments: `['Star Trek', 'TNG']`. The root's is empty. */
    crumbs: string[]
    folders: VideoFolder[]
    videos: VideoEntry[]
}

/**
 * Where this account stopped in one video.
 *
 * `updated_at` is 0 for a video nobody has started, which is what the server answers rather
 * than a 404: a player asking where to open wants a number, not a refusal to handle.
 */
export interface VideoProgress {
    video_id: string
    position_s: number
    finished: boolean
    updated_at: number
}

/** What the server is doing to the library right now. */
export type ScanPhase = 'idle' | 'walking' | 'probing' | 'done'

export interface VideoScanState {
    scanning: boolean
    phase: ScanPhase
    /** How many files the walk found. Zero until the walk has finished, which is why it is best effort. */
    total: number
    scanned: number
    walked: number
}

export interface VideoSubtitleTrack {
    /** `sidecar:<lang>` or `embed:<stream index>`. What a URL for the track is built from. */
    track_id: string
    kind: 'sidecar' | 'embedded'
    lang: string
    label: string
    format: string
    /** The server marks at most one, preferring English. */
    default: boolean
    /** Relative to the video sub-app, which does not know its own mount. Rebuilt on this side. */
    url: string
}

/** What one segment's transcode cost, as the stats stream reports it. */
export interface SegmentTiming {
    idx: number
    seconds: number
    /** Seconds spent per second of video. At or above 1 the encoder is falling behind. */
    realtime_ratio: number
    low_priority: boolean
    /** Which H.264 encoder produced it, which is how you tell whether the GPU engaged. */
    encoder: string
}

/** One video being streamed, as the server sees it. */
export interface VideoSessionStats {
    video_id: string
    name: string
    segments_total: number
    transcodes_done: number
    inflight_foreground: number[]
    inflight_prefetch: number[]
    recent: SegmentTiming[]
    avg_realtime_ratio: number | null
    idle_seconds: number
}

/** The transcode pool every stream on this server shares. */
export interface TranscodeBudget {
    max_workers: number
    foreground_in_flight: number
    background_in_flight: number
}

/** One frame of `/api/stats/stream`: the shared budget, and everybody streaming against it. */
export interface VideoStatsFrame {
    seg_len: number
    budget: TranscodeBudget
    sessions: VideoSessionStats[]
}

/**
 * The movie and series library: `/video/api/library/*`.
 *
 * Ids are integers and times are Unix seconds, unlike the folder browser's path ids. Artwork is a
 * path under the server root, or null; `api.library.artworkUrl` makes it an address.
 */
export type LibraryKind = 'movie' | 'series' | 'season' | 'episode'
export type LibrarySourceState = 'connected' | 'missing' | 'offline'
export type LibraryMatchState = 'unmatched' | 'matched' | 'nfo' | 'manual'

/** Where this account stopped in one movie or episode. Position 0 when never started. */
export interface LibraryProgress {
    position_s: number
    duration_s: number | null
    finished: boolean
    updated_at: number
}

/** A movie or a series, as a grid or a row draws one. */
export interface LibraryItemCard {
    id: number
    kind: 'movie' | 'series'
    title: string
    year: number | null
    poster_url: string | null
    connected: boolean
    added_at: number
    /** Movies only. */
    progress: LibraryProgress | null
    /** Series only. */
    episode_count?: number
    unwatched_count?: number
}

export interface LibrarySeasonCard {
    id: number
    series_id: number
    season_no: number
    title: string
    poster_url: string | null
    episode_count: number
    connected_count: number
    watched_count: number
}

export interface LibraryEpisodeCard {
    id: number
    series_id: number
    series_title: string
    season_id: number
    season_no: number
    episode_no: number
    title: string
    still_url: string | null
    air_date: string | null
    runtime_s: number | null
    connected: boolean
    progress: LibraryProgress | null
}

/** One file an item can be played from. Display names only: no disk path ever reaches here. */
export interface LibrarySourceView {
    id: number
    state: LibrarySourceState
    is_default: boolean
    folder_name: string
    file_name: string
    width: number | null
    height: number | null
    video_codec: string | null
    audio_codecs: string[]
    bitrate: number | null
    size: number
    duration_s: number | null
}

export interface LibraryCredit {
    person: string
    role: 'cast' | 'director' | 'writer'
    character: string | null
    profile_url: string | null
}

export interface LibraryItemDetail {
    id: number
    kind: LibraryKind
    title: string
    original_title: string | null
    year: number | null
    overview: string | null
    genres: string[]
    rating: number | null
    runtime_s: number | null
    poster_url: string | null
    backdrop_url: string | null
    still_url: string | null
    tmdb_id: number | null
    tvdb_id: number | null
    imdb_id: string | null
    match_state: LibraryMatchState
    connected: boolean
    added_at: number
    progress: LibraryProgress | null
    credits: LibraryCredit[]
    /** Movie and episode only, the default first. */
    sources: LibrarySourceView[]
    /** Null when nothing is connected. */
    default_source_id: number | null
    series: { id: number; title: string } | null
    season: { id: number; season_no: number } | null
    season_no: number | null
    episode_no: number | null
    air_date: string | null
    /** Episode only. */
    next_episode: LibraryEpisodeCard | null
}

export interface LibraryPage<T> {
    items: T[]
    total: number
    offset: number
    limit: number
}

export interface LibraryScanStatus {
    running: boolean
    phase: 'idle' | 'walking' | 'probing' | 'matching' | 'artwork'
    done: number
    total: number
    started_at: number | null
    finished_at: number | null
}

export interface LibraryStatus {
    scan: LibraryScanStatus
    keys: { tmdb: boolean; tvdb: boolean }
    folders: { online: number; offline: number }
}

/** Continue watching mixes both kinds; an episode is the one carrying `episode_no`. */
export interface LibraryHome {
    continue_watching: (LibraryItemCard | LibraryEpisodeCard)[]
    recent_movies: LibraryItemCard[]
    recent_episodes: LibraryEpisodeCard[]
}

export interface LibrarySearchResults {
    movies: LibraryItemCard[]
    series: LibraryItemCard[]
    episodes: LibraryEpisodeCard[]
}

export type LibraryFolderType = 'movies' | 'series'

/** A configured library folder, as only an admin sees it: the disk path is the point here. */
export interface LibraryFolderView {
    id: number
    path: string
    type: LibraryFolderType
    online: boolean
    items: number
    sources: number
    missing: number
    offline: number
    last_scan_at: number | null
}

/** One title a provider offers for a fix match. The poster is the provider's own image address. */
export interface LibraryMatchCandidate {
    provider: 'tmdb' | 'tvdb'
    provider_id: number
    title: string
    year: number | null
    overview: string | null
    poster_url: string | null
}

/** What a remove-missing run removes, or would remove on a dry run. */
export interface LibraryCleanup {
    sources: number
    items: number
}
