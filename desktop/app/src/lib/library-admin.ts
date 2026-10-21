/**
 * What the library's admin screens decide: which item a fix match is about, where the page goes
 * once it has one, and what a removal says before anything is removed.
 *
 * Kept out of the screens so the parts an admin relies on -- the provider id that is sent, the
 * counts a confirmation names, the dry run that comes first -- are exercised in Node.
 */

import { library } from '@/lib/api'
import { itemHref, seriesHref } from '@/lib/library'
import type {
    LibraryCleanup,
    LibraryFolderType,
    LibraryFolderView,
    LibraryItemDetail,
    LibraryMatchCandidate,
    LibraryMatchState,
} from '@/lib/types'

/** How a match came about, said small beside Fix match. */
export function matchStateLabel(state: LibraryMatchState): string {
    switch (state) {
        case 'unmatched':
            return 'Not matched'
        case 'matched':
            return 'Matched'
        case 'nfo':
            return 'Matched from .nfo'
        case 'manual':
            return 'Matched by hand'
    }
}

/** The item a fix match changes, and what the provider is first asked for. */
export interface MatchTarget {
    itemId: number
    kind: 'movie' | 'series'
    title: string
    year: number | null
    matchState: LibraryMatchState | null
    /** True when the page is an episode and the match is its series'. */
    parent: boolean
}

/**
 * What Fix match on this page is about: a movie or a series itself; for an episode (or a season)
 * its series, since an episode is matched through the show it belongs to. Null when there is
 * nothing to match: an episode that does not say which series it is in.
 */
export function matchTarget(detail: LibraryItemDetail): MatchTarget | null {
    if (detail.kind === 'movie' || detail.kind === 'series') {
        return {
            itemId: detail.id,
            kind: detail.kind,
            title: detail.title,
            year: detail.year,
            matchState: detail.match_state,
            parent: false,
        }
    }
    if (detail.series === null) return null
    return {
        itemId: detail.series.id,
        kind: 'series',
        title: detail.series.title,
        year: null,
        matchState: null,
        parent: true,
    }
}

/**
 * The year field as the search sends it: blank is no year, four digits are one, and anything
 * else is a mistake to point at rather than a search for the wrong thing.
 */
export function yearOf(text: string): number | null | 'invalid' {
    const trimmed = text.trim()
    if (trimmed === '') return null
    if (!/^\d{4}$/.test(trimmed)) return 'invalid'
    return Number(trimmed)
}

/** What a fix match left: the item as it now is, and where to go when that is another item. */
export interface MatchOutcome {
    detail: LibraryItemDetail
    /**
     * The surviving item's page when the match merged this one into an item that already had
     * that title -- this page's item no longer exists. Null when it is the same item.
     */
    moved: string | null
}

function landing(target: MatchTarget, detail: LibraryItemDetail): MatchOutcome {
    if (detail.id === target.itemId) return { detail, moved: null }
    return { detail, moved: detail.kind === 'series' ? seriesHref(detail.id) : itemHref(detail.id) }
}

/** Match the target to the candidate somebody picked. */
export async function applyMatch(
    target: MatchTarget,
    candidate: Pick<LibraryMatchCandidate, 'provider' | 'provider_id'>,
): Promise<MatchOutcome> {
    return landing(target, await library.match(target.itemId, candidate))
}

/** Back to the title the file name gives it. */
export async function clearMatch(target: MatchTarget): Promise<MatchOutcome> {
    return landing(target, await library.unmatch(target.itemId))
}

export const FOLDER_TYPES: readonly { value: LibraryFolderType; label: string }[] = [
    { value: 'movies', label: 'Movies' },
    { value: 'series', label: 'Series' },
]

function counted(count: number, one: string, many: string): string {
    return `${count.toLocaleString('en')} ${count === 1 ? one : many}`
}

/** A folder's counts in one line: `412 items · 430 sources · 3 missing`. */
export function folderCounts(folder: LibraryFolderView): string {
    const facts = [counted(folder.items, 'item', 'items'), counted(folder.sources, 'source', 'sources')]
    if (folder.missing > 0) facts.push(`${folder.missing.toLocaleString('en')} missing`)
    if (folder.offline > 0) facts.push(`${folder.offline.toLocaleString('en')} offline`)
    return facts.join(' · ')
}

/** When a folder was last read, said the way a person would. */
export function scannedLabel(lastScanAt: number | null, nowS: number): string {
    if (lastScanAt === null) return 'Not scanned yet'
    const ago = Math.max(0, nowS - lastScanAt)
    if (ago < 60) return 'Scanned just now'
    if (ago < 3600) return `Scanned ${String(Math.floor(ago / 60))} min ago`
    if (ago < 86_400) return `Scanned ${String(Math.floor(ago / 3600))} h ago`
    const days = Math.floor(ago / 86_400)
    return `Scanned ${counted(days, 'day', 'days')} ago`
}

/**
 * What removing a folder drops, said before it is done.
 *
 * Its sources go; an item goes with them only when none of its files is in another folder, so the
 * item count is an upper bound and is said as one.
 */
export function folderRemovalText(folder: Pick<LibraryFolderView, 'items' | 'sources'>): string {
    if (folder.sources === 0)
        return 'Nothing in the library comes from this folder. The files on disk are not touched.'
    return (
        `Its ${counted(folder.sources, 'source', 'sources')} leave the library, and so do ` +
        `${folder.items === 1 ? 'the item' : `up to ${counted(folder.items, 'item', 'items')}`} ` +
        'with no file in another folder, watch progress included. The files on disk are not touched.'
    )
}

/** What a remove-missing run would remove, said before it runs. Null when there is nothing. */
export function missingText(counts: LibraryCleanup): string | null {
    if (counts.sources === 0 && counts.items === 0) return null
    return (
        `${counted(counts.sources, 'missing source', 'missing sources')} and ` +
        `${counted(counts.items, 'item', 'items')} left with no source will be removed, watch progress included. ` +
        'Offline sources are kept.'
    )
}

/** A remove-missing run that has counted what it would remove and waits for a yes. */
export interface MissingPreview {
    counts: LibraryCleanup
    /** Remove them, for real. What it answers is what was removed, which may differ by now. */
    confirm: () => Promise<LibraryCleanup>
}

/** Count first: nothing is removed until the counts have been seen and `confirm` is called. */
export async function previewMissing(): Promise<MissingPreview> {
    const counts = await library.removeMissing(true)
    return { counts, confirm: () => library.removeMissing(false) }
}
