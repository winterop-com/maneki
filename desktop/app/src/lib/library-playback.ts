/**
 * What the library player asks the server before and after a film plays.
 *
 * Kept out of the page so the two decisions a viewer notices -- where it opens, and what happens
 * when the disk under it goes away -- are exercised against a stubbed `fetch` in Node.
 */

import { library } from '@/lib/api'
import { alternativeSource, chooseSource } from '@/lib/library'
import type { LibraryItemDetail, LibrarySourceView } from '@/lib/types'
import { resumeAt } from '@/lib/video'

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
