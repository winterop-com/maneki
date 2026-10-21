/**
 * What the library player asks the server before and after a film plays.
 *
 * Kept out of the page so the two decisions a viewer notices -- where it opens, and what happens
 * when the disk under it goes away -- are exercised against a stubbed `fetch` in Node.
 */

import { library } from '@/lib/api'
import { alternativeSource, chooseSource } from '@/lib/library'
import type { LibraryItemDetail, LibrarySourceView } from '@/lib/types'
import { keepsPlace, resumeAt } from '@/lib/video'

/** What the player opens with. */
export interface Playback {
    detail: LibraryItemDetail
    /** Null when nothing is connected: the screen says why instead of playing. */
    source: LibrarySourceView | null
    /** Seconds in. Progress is the item's, so it holds whichever source plays. */
    resumeS: number
}

/**
 * The item, the source a Play means, and where this account stopped in it.
 *
 * A progress read that fails starts at the top, as the folder browser's player does; the item
 * failing is the screen's refusal to draw.
 */
export async function openPlayback(itemId: number, requested: number | null): Promise<Playback> {
    const [detail, saved] = await Promise.all([
        library.item(itemId),
        library.readProgress(itemId).catch(() => null),
    ])
    return { detail, source: chooseSource(detail, requested), resumeS: resumeAt(saved ?? detail.progress) }
}

/** What a playback failure turned out to be. */
export type Failure =
    | { kind: 'disconnected'; detail: LibraryItemDetail | null; alternative: LibrarySourceView | null }
    | { kind: 'other' }

/**
 * Whether the player failed because its source is no longer connected, and what else could play.
 *
 * The server answers 409 for a source it found gone on play. Then the item is read again, because
 * the same check has just moved that source to missing, and another connected one is offered. Any
 * other failure is the player's own to report and retry.
 */
export async function diagnoseFailure(itemId: number, sourceId: number): Promise<Failure> {
    if ((await library.manifestStatus(sourceId)) !== 409) return { kind: 'other' }
    const detail = await library.item(itemId).catch(() => null)
    return {
        kind: 'disconnected',
        detail,
        alternative: detail === null ? null : alternativeSource(detail, sourceId),
    }
}

/** How far the playhead moves while playing before the server is told: the WatchPage's. */
export const SAVE_EVERY_S = 10

/** How far short of where it ended a later reading may be and still be the same ending. */
const END_SLACK_S = 1

/**
 * What one source's player tells the server while it plays.
 *
 * One per source: a switch to another copy ends this one (`left`) and starts the next.
 */
export interface PlaybackReporter {
    /** The playhead as read once a tick: where it is, and whether it is moving. */
    tick: (positionS: number, paused: boolean) => void
    /** The player was sent to the saved place: that is where the viewer is, before it plays. */
    resumed: (positionS: number) => void
    /**
     * Playback stopped where it stands. The transcode ahead of it stops too, as the folder
     * browser's does: nobody is watching a paused film, and the next segment asked for starts it
     * again from there.
     */
    paused: () => void
    /** Ran out: said outright as finished, at the whole length. */
    ended: () => void
    /** The player is going -- the page hidden or left, another copy chosen: keep the place, stop the transcode. */
    left: () => void
    /** Where the playhead was last read. */
    position: () => number
}

/**
 * The reports for one source of one item.
 *
 * A report after the end that says the same place again leaves the server's `finished` alone:
 * the pause the player raises as it runs out, and leaving the screen on the last frame, are not
 * a viewer stopping short of the credits.
 */
export function playbackReporter(
    itemId: number,
    sourceId: number,
    durationS: number | null,
): PlaybackReporter {
    let at = 0
    let moved = false
    let savedAt = 0
    let wasPaused = true
    let endedAt: number | null = null

    const save = (positionS: number, finished: boolean): void => {
        if (!keepsPlace(positionS, finished, moved)) return
        if (!finished && endedAt !== null) {
            if (positionS >= endedAt - END_SLACK_S) return
            endedAt = null
        }
        savedAt = positionS
        if (finished) endedAt = positionS
        library
            .saveProgress(itemId, {
                position_s: finished && durationS !== null ? durationS : positionS,
                duration_s: durationS,
                source_id: sourceId,
                finished: finished ? true : undefined,
            })
            .catch(() => {
                // A lost report is one the next tick makes again.
            })
    }

    return {
        tick: (positionS, paused) => {
            at = positionS
            if (positionS > 0) moved = true
            // The transition, not the state: a paused player would otherwise report every tick.
            if (paused && !wasPaused) save(positionS, false)
            wasPaused = paused
            if (!paused && Math.abs(positionS - savedAt) >= SAVE_EVERY_S) save(positionS, false)
        },
        resumed: (positionS) => {
            // The saved place is what the server already holds: no report until it moves on.
            at = positionS
            savedAt = positionS
            moved = true
        },
        paused: () => {
            library.cancelSession(sourceId)
        },
        ended: () => {
            save(at, true)
            wasPaused = true
        },
        left: () => {
            save(at, false)
            library.cancelSession(sourceId)
        },
        position: () => at,
    }
}
