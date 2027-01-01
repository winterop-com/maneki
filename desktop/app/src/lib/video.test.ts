import { describe, expect, it } from 'vitest'

import type {
    VideoBrowse,
    VideoEntry,
    VideoFolder,
    VideoProgress,
    VideoScanState,
    VideoSessionStats,
    VideoStatsFrame,
    VideoSubtitleTrack,
} from '@/lib/types'
import type { PlaybackSample } from '@/lib/video'
import {
    keepsPlace,
    bitrateLabel,
    browseHref,
    compareNames,
    crumbsOf,
    encoderOf,
    episodeName,
    fileSize,
    folderRefusal,
    hlsPath,
    neighbours,
    otherStreams,
    parentOf,
    playsHlsItself,
    posterPath,
    preferredSubtitles,
    resolutionLabel,
    resumeAt,
    rowsOf,
    sampleOf,
    scanProgress,
    sessionFor,
    started,
    STARTED_AFTER_S,
    STREAM_TONE,
    streamRows,
    streamVerdict,
    subtitleKey,
    subtitleLabel,
    subtitleNote,
    subtitlePath,
    thumbnailPath,
    watchHref,
} from '@/lib/video'

const MOUNT = '/video/api'

function folder(name: string, relPath = name, count = 1): VideoFolder {
    return { name, rel_path: relPath, video_count: count }
}

function video(name: string, id = name): VideoEntry {
    return {
        id,
        name,
        size_bytes: 1_000_000,
        rel_path: `${name}.mkv`,
        duration_s: 60,
        subtitles: [],
    }
}

function browse(folders: VideoFolder[], videos: VideoEntry[]): VideoBrowse {
    return { rel_path: '', crumbs: [], folders, videos }
}

function track(partial: Partial<VideoSubtitleTrack>): VideoSubtitleTrack {
    return {
        track_id: 'embed:0',
        kind: 'embedded',
        lang: 'en',
        label: 'English',
        format: 'subrip',
        default: false,
        url: '',
        ...partial,
    }
}

function saved(partial: Partial<VideoProgress>): VideoProgress {
    return { video_id: 'v1', position_s: 0, finished: false, updated_at: 1, ...partial }
}

function sample(partial: Partial<PlaybackSample> = {}): PlaybackSample {
    return {
        paused: false,
        bufferAheadS: 20,
        bandwidthBps: 5_000_000,
        readyState: 4,
        droppedFrames: null,
        totalFrames: null,
        ...partial,
    }
}

function session(partial: Partial<VideoSessionStats> = {}): VideoSessionStats {
    return {
        video_id: 'one',
        name: 'One',
        segments_total: 100,
        transcodes_done: 10,
        inflight_foreground: [],
        inflight_prefetch: [],
        recent: [],
        avg_realtime_ratio: 0.3,
        idle_seconds: 0,
        ...partial,
    }
}

describe('crumbsOf', () => {
    it('gives nothing for the root', () => {
        expect(crumbsOf('')).toEqual([])
    })

    it('builds a path per segment', () => {
        expect(crumbsOf('Star Trek/TNG/S01')).toEqual([
            { name: 'Star Trek', path: 'Star Trek' },
            { name: 'TNG', path: 'Star Trek/TNG' },
            { name: 'S01', path: 'Star Trek/TNG/S01' },
        ])
    })

    it('drops stray separators rather than making a nameless crumb', () => {
        expect(crumbsOf('/films//noir/')).toEqual([
            { name: 'films', path: 'films' },
            { name: 'noir', path: 'films/noir' },
        ])
    })
})

describe('browseHref', () => {
    it('sends the root to the section rather than to an empty folder', () => {
        expect(browseHref('')).toBe('/video')
    })

    it('escapes each segment on its own, so a separator survives', () => {
        expect(browseHref('Star Trek & co/S01')).toBe('/video/browse/Star%20Trek%20%26%20co/S01')
    })
})

describe('watchHref', () => {
    it('escapes an id that holds separators', () => {
        expect(watchHref('Star Trek-S01-one')).toBe('/video/v/Star%20Trek-S01-one')
    })
})

describe('parentOf', () => {
    it('answers the root for a file at the top', () => {
        expect(parentOf('film.mkv')).toBe('')
    })

    it('answers the folder a file sits in', () => {
        expect(parentOf('Star Trek/TNG/S01/one.mkv')).toBe('Star Trek/TNG/S01')
    })

    it('ignores a trailing separator', () => {
        expect(parentOf('Star Trek/TNG/')).toBe('Star Trek')
    })
})

describe('compareNames', () => {
    it('sorts a number by its value rather than its characters', () => {
        expect(['S10', 'S2', 'S1'].toSorted(compareNames)).toEqual(['S1', 'S2', 'S10'])
    })

    it('does not treat case as a second alphabet', () => {
        expect(compareNames('alpha', 'Alpha')).toBe(0)
    })
})

describe('rowsOf', () => {
    it('puts every folder above every file', () => {
        const rows = rowsOf(browse([folder('zebra')], [video('alpha')]))
        expect(rows.map((row) => row.kind)).toEqual(['folder', 'video'])
    })

    it('sorts each group by name, numerically', () => {
        const rows = rowsOf(
            browse([folder('S10'), folder('S2')], [video('ep10'), video('ep2'), video('ep1')]),
        )
        expect(rows.map((row) => row.name)).toEqual(['S2', 'S10', 'ep1', 'ep2', 'ep10'])
    })

    it('keys a folder apart from a video of the same name', () => {
        const rows = rowsOf(browse([folder('same')], [video('same', 'same')]))
        expect(new Set(rows.map((row) => row.key)).size).toBe(2)
    })
})

describe('subtitleKey', () => {
    it('takes the language out of a sidecar id', () => {
        expect(subtitleKey('sidecar:no')).toBe('no')
    })

    it('spells an embedded stream the way the endpoint does', () => {
        expect(subtitleKey('embed:12')).toBe('embed-12')
    })

    it('takes the key out of a track of YouTube', () => {
        expect(subtitleKey('youtube:auto-en')).toBe('auto-en')
    })

    it('passes a shape it does not know through untouched', () => {
        expect(subtitleKey('forced-en')).toBe('forced-en')
    })
})

describe('subtitleLabel', () => {
    it('keeps the label the server wrote', () => {
        expect(subtitleLabel('embed:2', 'en', 'English (SDH)')).toBe('English (SDH)')
    })

    it('falls back to the tag in capitals', () => {
        expect(subtitleLabel('sidecar:no', 'no', '')).toBe('NO')
    })

    it('names an embedded track by its index when nothing said a language', () => {
        expect(subtitleLabel('embed:3', 'und', null)).toBe('Track 3')
    })

    it('says Subtitles for a sidecar that named no language', () => {
        expect(subtitleLabel('sidecar:und', 'und')).toBe('Subtitles')
    })
})

describe('where a video opens', () => {
    it('opens at the top when nobody has watched it', () => {
        expect(resumeAt(null)).toBe(0)
        expect(started(null)).toBe(false)
        expect(started(undefined)).toBe(false)
    })

    it('carries on from where somebody stopped', () => {
        expect(resumeAt(saved({ position_s: 610 }))).toBe(610)
        expect(started(saved({ position_s: 610 }))).toBe(true)
    })

    it('starts a finished video again rather than resuming into its credits', () => {
        expect(resumeAt(saved({ position_s: 2650, finished: true }))).toBe(0)
        expect(started(saved({ position_s: 2650, finished: true }))).toBe(false)
    })

    it('treats the first few seconds as never having started', () => {
        expect(resumeAt(saved({ position_s: STARTED_AFTER_S - 1 }))).toBe(0)
        expect(started(saved({ position_s: STARTED_AFTER_S - 1 }))).toBe(false)
        expect(resumeAt(saved({ position_s: STARTED_AFTER_S }))).toBe(STARTED_AFTER_S)
    })
})

describe('episodeName', () => {
    const season = [
        'Star Trek The Next Generation - S03E03 - The Survivors',
        'Star Trek The Next Generation - S03E04 - Who Watches the Watchers',
        'Star Trek The Next Generation - S03E05 - The Bonding',
    ]

    it('leads with the episode number, which is what somebody is looking for', () => {
        expect(episodeName(season[1] ?? '', season)).toBe('S03E04 - Who Watches the Watchers')
    })

    it('finds the number whatever case the release wrote it in', () => {
        expect(episodeName('The Wire s01e01 Pilot', [])).toBe('s01e01 Pilot')
    })

    it('takes off what every other name in the folder shares, at a word boundary', () => {
        const parts = ['The Lord of the Rings - Part 1', 'The Lord of the Rings - Part 2']
        expect(episodeName(parts[0] ?? '', parts)).toBe('Part 1')
    })

    it('cuts words rather than characters, so a shared first letter is not a cut', () => {
        const titles = ['The Hunted', 'The High Ground']
        expect(episodeName(titles[0] ?? '', titles)).toBe('Hunted')
    })

    it('keeps a name whose folder shares nothing with it', () => {
        expect(episodeName('Arrival', ['Arrival', 'Dune', 'Solaris'])).toBe('Arrival')
    })

    it('keeps a name that is the only thing in its folder', () => {
        const alone = 'Star Trek The Next Generation'
        expect(episodeName(alone, [alone])).toBe(alone)
        expect(episodeName(alone, [])).toBe(alone)
    })

    it('never answers with nothing, however much the names have in common', () => {
        const same = ['A B C', 'A B C D']
        expect(episodeName(same[0] ?? '', same)).toBe('A B C')
    })

    it('leaves a name that already starts with its number alone', () => {
        expect(episodeName('S03E04 - Who Watches the Watchers', ['S03E05 - The Bonding'])).toBe(
            'S03E04 - Who Watches the Watchers',
        )
    })
})

describe('neighbours', () => {
    const season = [video('S01E10'), video('S01E02'), video('S01E01')]

    it('steps in the order the listing draws, not the order the wire answered', () => {
        const around = neighbours(season, 'S01E02')
        expect(around.previous?.id).toBe('S01E01')
        expect(around.next?.id).toBe('S01E10')
    })

    it('stops at either end rather than wrapping round', () => {
        expect(neighbours(season, 'S01E01').previous).toBeNull()
        expect(neighbours(season, 'S01E10').next).toBeNull()
    })

    it('answers nothing about a video the folder does not hold', () => {
        expect(neighbours(season, 'nowhere')).toEqual({ previous: null, next: null })
    })
})

describe('subtitleNote', () => {
    it('says nothing while the read is in flight', () => {
        expect(subtitleNote(null)).toBeNull()
    })

    it('says so when the file offers none, rather than leaving the fact off', () => {
        expect(subtitleNote(0)).toBe('no subtitles')
    })

    it('counts what there is, singular for one', () => {
        expect(subtitleNote(1)).toBe('1 subtitle')
        expect(subtitleNote(2)).toBe('2 subtitles')
    })
})

describe('preferredSubtitles', () => {
    it('registers English first, then the others the file has', () => {
        // Only English was offered, so a film's other languages could not be chosen at all.
        const chosen = preferredSubtitles([
            track({ track_id: 'embed:0', lang: 'pl', label: 'Polish' }),
            track({ track_id: 'embed:1', lang: 'en', label: 'English' }),
            track({ track_id: 'embed:2', lang: 'vi', label: 'Vietnamese' }),
        ])
        expect(chosen.map((one) => one.track_id)).toEqual(['embed:1', 'embed:0', 'embed:2'])
    })

    it('offers the full track before the forced one in the same language', () => {
        // With no English, only the first track was offered, and here that was the forced one:
        // 21 cues of signs, and the film's full Italian could not be reached.
        const chosen = preferredSubtitles([
            track({ track_id: 'embed:2', lang: 'ita', label: 'Ita (forced)' }),
            track({ track_id: 'embed:3', lang: 'ita', label: 'Ita' }),
        ])
        expect(chosen.map((one) => one.track_id)).toEqual(['embed:3', 'embed:2'])
    })

    it('registers no more than four, since each is an extraction in front of playback', () => {
        const many = Array.from({ length: 10 }, (_, index) =>
            track({ track_id: `embed:${String(index)}`, lang: 'pl', label: `Polish ${String(index)}` }),
        )
        expect(preferredSubtitles(many)).toHaveLength(4)
    })

    it('puts the hearing-impaired English variant above the plain one', () => {
        const chosen = preferredSubtitles([
            track({ track_id: 'embed:1', lang: 'en', label: 'English' }),
            track({ track_id: 'embed:2', lang: 'eng', label: 'English SDH' }),
        ])
        expect(chosen.map((one) => one.track_id)).toEqual(['embed:2', 'embed:1'])
    })

    it('leads with whatever the server marked', () => {
        const chosen = preferredSubtitles([
            track({ track_id: 'embed:1', lang: 'en', label: 'English' }),
            track({ track_id: 'embed:9', lang: 'no', label: 'Norwegian', default: true }),
        ])
        expect(chosen[0]?.track_id).toBe('embed:9')
    })

    it('offers one track rather than an empty menu when nothing is English', () => {
        const chosen = preferredSubtitles([track({ track_id: 'embed:4', lang: 'pl', label: 'Polish' })])
        expect(chosen.map((one) => one.track_id)).toEqual(['embed:4'])
    })

    it('answers nothing for a file with no subtitles at all', () => {
        expect(preferredSubtitles([])).toEqual([])
    })
})

describe('paths', () => {
    it('escapes an id that holds what a filename holds', () => {
        expect(thumbnailPath(MOUNT, 'Star Trek/S01 & more')).toBe(
            '/video/api/videos/Star%20Trek%2FS01%20%26%20more/thumbnail',
        )
    })

    it('busts the cache only when there is a token', () => {
        expect(thumbnailPath(MOUNT, 'one')).toBe('/video/api/videos/one/thumbnail')
        expect(posterPath(MOUNT, 'one', 2)).toBe('/video/api/videos/one/poster?v=2')
    })

    it('points the player at the manifest', () => {
        expect(hlsPath(MOUNT, 'one')).toBe('/video/api/videos/one/hls/index.m3u8')
    })

    it('builds a subtitle URL the way the endpoint spells one', () => {
        expect(subtitlePath(MOUNT, 'one', 'embed:2')).toBe('/video/api/videos/one/subtitles/embed-2')
    })
})

describe('fileSize', () => {
    it('writes gigabytes past a gigabyte and megabytes under it', () => {
        expect(fileSize(1_407_531_619)).toBe('1.41 GB')
        expect(fileSize(695_002_256)).toBe('695 MB')
    })

    it('says nothing useful about a size that is not one', () => {
        expect(fileSize(Number.NaN)).toBe('?')
    })
})

describe('resolutionLabel', () => {
    it('names the rungs by height', () => {
        expect(resolutionLabel(3840, 2160)).toBe('4K')
        expect(resolutionLabel(1920, 1080)).toBe('1080p')
        expect(resolutionLabel(1280, 720)).toBe('720p')
    })

    it('calls an ultra-wide by the rung its height sits on', () => {
        expect(resolutionLabel(1920, 800)).toBe('720p')
    })

    it('spells out a size below the lowest rung', () => {
        expect(resolutionLabel(640, 360)).toBe('640x360')
    })

    it('answers nothing where there is no size to name', () => {
        expect(resolutionLabel(0, 0)).toBeNull()
    })
})

describe('bitrateLabel', () => {
    it('quotes a link in megabits', () => {
        expect(bitrateLabel(4_200_000)).toBe('4.2 Mbit/s')
    })

    it('draws a dash where nothing measured one', () => {
        expect(bitrateLabel(null)).toBe('-')
    })
})

function state(partial: Partial<VideoScanState>): VideoScanState {
    return { scanning: true, phase: 'walking', total: 0, scanned: 0, walked: 0, ...partial }
}

describe('scanProgress', () => {
    it('counts what the walk has found while there is no total', () => {
        const progress = scanProgress(state({ phase: 'walking', walked: 42 }))
        expect(progress).toEqual({ title: 'Discovering files', detail: '42 files found', ratio: 0 })
    })

    it('is a real fraction once the walk has finished', () => {
        const progress = scanProgress(state({ phase: 'probing', total: 200, scanned: 50 }))
        expect(progress.title).toBe('Scanning the library')
        expect(progress.detail).toBe('50 of 200 videos')
        expect(progress.ratio).toBeCloseTo(0.25)
    })

    it('never fills past the end when a rescan finds fewer files', () => {
        expect(scanProgress(state({ phase: 'probing', total: 10, scanned: 12 })).ratio).toBe(1)
    })

    it('says something before the first poll has answered', () => {
        expect(scanProgress(null).title).toBe('Reading the library')
    })
})

describe('stats frames', () => {
    const frame: VideoStatsFrame = {
        seg_len: 6,
        budget: { max_workers: 4, foreground_in_flight: 1, background_in_flight: 0 },
        sessions: [session({ video_id: 'mine' }), session({ video_id: 'theirs' })],
    }

    it('picks this video out of the frame', () => {
        expect(sessionFor(frame, 'mine')?.video_id).toBe('mine')
        expect(sessionFor(frame, 'absent')).toBeNull()
    })

    it('counts everybody else on the same pool', () => {
        expect(otherStreams(frame, 'mine')).toBe(1)
        expect(otherStreams(null, 'mine')).toBe(0)
    })

    it('reads the encoder off the most recent segment', () => {
        const withRecent = session({
            recent: [
                { idx: 1, seconds: 1, realtime_ratio: 0.2, low_priority: false, encoder: 'libx264' },
                {
                    idx: 2,
                    seconds: 1,
                    realtime_ratio: 0.2,
                    low_priority: false,
                    encoder: 'h264_videotoolbox',
                },
            ],
        })
        expect(encoderOf(withRecent)).toBe('h264_videotoolbox')
        expect(encoderOf(session())).toBeNull()
        expect(encoderOf(null)).toBeNull()
    })

    it('says the server half as rows under the player half', () => {
        const mine = {
            ...frame,
            sessions: [
                session({
                    video_id: 'mine',
                    transcodes_done: 3,
                    segments_total: 10,
                    avg_realtime_ratio: 0.42,
                }),
            ],
        }
        expect(streamRows(mine, 'mine')).toEqual([
            { label: 'Transcode', value: '0.42x realtime' },
            { label: 'Encoder', value: '-' },
            { label: 'Encoder load', value: '1fg / 0bg / 4' },
            { label: 'Segments', value: '3 of 10' },
            { label: 'Other streams', value: '0' },
        ])
    })

    it('dashes every server fact before the first frame', () => {
        expect(streamRows(null, 'mine').every((row) => row.value === '-')).toBe(true)
    })

    it('inks only a stall as a fault', () => {
        expect(STREAM_TONE).toEqual({
            healthy: 'good',
            buffering: 'warning',
            stalled: 'critical',
            idle: 'neutral',
        })
    })
})

describe('streamVerdict', () => {
    it('says nothing is wrong before the first sample', () => {
        expect(streamVerdict(null, null)).toEqual({ level: 'idle', text: 'connecting' })
    })

    it('does not call a paused player a fault', () => {
        expect(streamVerdict(sample({ paused: true, bufferAheadS: 0 }), null).level).toBe('idle')
    })

    it('calls a comfortable buffer healthy whatever the encoder is doing', () => {
        const verdict = streamVerdict(sample({ bufferAheadS: 20 }), session({ avg_realtime_ratio: 1.4 }))
        expect(verdict.level).toBe('healthy')
        expect(verdict.text).toBe('healthy, 20s buffered ahead')
    })

    it('calls a player with nothing decoded stalled', () => {
        const verdict = streamVerdict(sample({ bufferAheadS: 0, readyState: 0 }), null)
        expect(verdict).toEqual({ level: 'stalled', text: 'stalled, waiting for data' })
    })

    it('blames the encoder when it is transcoding at realtime', () => {
        const verdict = streamVerdict(sample({ bufferAheadS: 3 }), session({ avg_realtime_ratio: 1.2 }))
        expect(verdict.level).toBe('buffering')
        expect(verdict.text).toBe('encoder-bound, transcoding at 1.2x realtime')
    })

    it('blames the link when the segments are ready and the buffer is not', () => {
        const verdict = streamVerdict(
            sample({ bufferAheadS: 2, bandwidthBps: 1_500_000 }),
            session({ avg_realtime_ratio: 0.2, transcodes_done: 30 }),
        )
        expect(verdict.level).toBe('buffering')
        expect(verdict.text).toBe('network-bound, segments ready but arriving at 1.5 Mbit/s')
    })

    it('says plainly that it is buffering when nothing has been transcoded yet', () => {
        const verdict = streamVerdict(sample({ bufferAheadS: 4 }), null)
        expect(verdict).toEqual({ level: 'buffering', text: 'buffering, 4s ahead' })
    })
})

describe('a film among the others in a collection', () => {
    const films = [
        '01 - Star Trek - The Motion Picture (1979) 1080p h264 Ac3 5.1 Ita Eng Sub Ita Eng-MIRCrew',
        '02 - Star Trek - The Wrath of Khan (1982) 1080p h264 Ac3 5.1 Ita Eng Sub Ita Eng-MIRCrew',
        '03 - Star Trek - The Search for Spock (1984) 1080p h264-MIRCrew',
    ]

    it('is its own title and year, not the numbering and the release tags', () => {
        // Every film read "01 - Star Trek - The ...", the part that differs cut off past the edge.
        expect(films.map((film) => episodeName(film, films))).toEqual([
            'The Motion Picture (1979)',
            'The Wrath of Khan (1982)',
            'The Search for Spock (1984)',
        ])
    })

    it('a single film keeps its name, without the release tags after the year', () => {
        expect(episodeName(films[0]!, [films[0]!])).toBe('Star Trek - The Motion Picture (1979)')
    })
})

describe('what a missing folder says', () => {
    it('says it in the reader’s words, not the server’s', () => {
        // A bad folder link showed "no such folder under videos/: 'Nope/Nothing'".
        expect(folderRefusal("no such folder under videos/: 'Nope/Nothing'")).toBe(
            'That folder is not in the video library.',
        )
        expect(folderRefusal('The server did not answer.')).toBe('The server did not answer.')
    })
})

describe('a film in a folder holding something else too', () => {
    const folder = [
        '01 - Star Trek - The Motion Picture (1979) 1080p h264 Ac3 5.1 Ita Eng Sub Ita Eng-MIRCrew',
        '02 - Star Trek - The Wrath of Khan (1982) 1080p h264 Ac3 5.1 Ita Eng Sub Ita Eng-MIRCrew',
        'James Bond-Never Say Never Again 1983.2160p.UHDrip.SDR.DTS.5.1-DDR',
    ]

    it('is cut against the names it shares a start with, not the odd one out', () => {
        // One Bond film in the collection meant nothing was shared and no title was cut.
        expect(episodeName(folder[1]!, folder)).toBe('The Wrath of Khan (1982)')
    })

    it('loses the release tags after an unbracketed year too', () => {
        expect(episodeName(folder[2]!, folder)).toBe('James Bond-Never Say Never Again 1983')
    })
})

describe('which place is worth saving', () => {
    it('keeps the start once the playhead has been somewhere else this visit', () => {
        // Scrubbed back to 0 from 603 and left: the 0 was dropped, and it reopened at 603.
        expect(keepsPlace(0, false, true)).toBe(true)
    })

    it('does not save the start of a visit that has not moved yet', () => {
        // Opened and left before the resume seek landed: saving 0 would wipe the place.
        expect(keepsPlace(0, false, false)).toBe(false)
        expect(keepsPlace(42, false, false)).toBe(true)
        expect(keepsPlace(0, true, false)).toBe(true)
    })
})

describe('who plays the HLS', () => {
    const safari =
        'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Safari/605.1.15'
    const webview = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko)'
    const iphone =
        'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/130.0 Mobile/15E148 Safari/604.1'
    const chrome =
        'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36'
    const electron =
        'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) maneki/1.0 Chrome/130.0 Electron/33.0 Safari/537.36'
    const firefox = 'Mozilla/5.0 (X11; Linux x86_64; rv:130.0) Gecko/20100101 Firefox/130.0'

    it('is the browser itself on Apple WebKit, the macOS webview and every iPhone browser included', () => {
        expect(playsHlsItself(safari)).toBe(true)
        expect(playsHlsItself(webview)).toBe(true)
        expect(playsHlsItself(iphone)).toBe(true)
    })

    it('is hls.js on Chromium, Electron and Firefox', () => {
        expect(playsHlsItself(chrome)).toBe(false)
        expect(playsHlsItself(electron)).toBe(false)
        expect(playsHlsItself(firefox)).toBe(false)
    })
})

describe("the player's stats as the verdict reads them", () => {
    it('is nothing before the first reading', () => {
        expect(sampleOf(null)).toBeNull()
    })

    it('reads a stopped player as paused, and carries the rest across', () => {
        const read = sampleOf({
            resolution: { width: 1920, height: 1080 },
            bitrate: 4_000_000,
            bandwidth: 9_000_000,
            bufferAhead: 12,
            droppedFrames: 3,
            totalFrames: 900,
            level: 0,
            levels: 1,
            engine: 'hls.js',
            live: false,
            playing: false,
            readyState: 4,
        })
        expect(read).toEqual({
            paused: true,
            bufferAheadS: 12,
            bandwidthBps: 9_000_000,
            readyState: 4,
            droppedFrames: 3,
            totalFrames: 900,
        })
    })
})
