/**
 * The library's scan, as every library screen sees it: one store, asked by whoever is watching.
 *
 * The strip's indicator watches it on every library screen; the admin's Rescan and the folders
 * screen start a scan and then watch the same answer, so the indicator moves the moment one is
 * asked for and the folders screen can read its counts again when it ends.
 */

import { library } from '@/lib/api'
import { createStore } from '@/lib/store'
import type { LibraryScanStatus } from '@/lib/types'

/** How often `/status` is asked while a scan runs. Once it has stopped, it is not asked again. */
const SCAN_POLL_MS = 2000

/** The last answer, or null before there was one. */
export const libraryScan = createStore<LibraryScanStatus | null>(null)

let watchers = 0
let timer: number | undefined
// Which ask is the latest: an answer to an older one is dropped rather than drawn.
let asked = 0

function stopAsking(): void {
    window.clearTimeout(timer)
    timer = undefined
}

async function look(): Promise<void> {
    stopAsking()
    const mine = ++asked
    try {
        const status = await library.status()
        if (mine !== asked) return
        libraryScan.set(status.scan)
        if (status.scan.running && watchers > 0) timer = window.setTimeout(() => void look(), SCAN_POLL_MS)
    } catch {
        // No indicator is the honest answer from a server that did not say.
    }
}

/**
 * Watch the scan: asked now, then every couple of seconds while one runs. The returned function
 * stops watching; the last watcher to go stops the asking.
 */
export function watchScan(): () => void {
    watchers += 1
    if (watchers === 1) void look()
    return () => {
        watchers -= 1
        if (watchers === 0) stopAsking()
    }
}

/**
 * A scan has just been asked for, by Rescan or by a folder change: show it running at once and
 * ask after one interval, because a job that has only been requested may not say so yet.
 */
export function scanRequested(): void {
    const was = libraryScan.get()
    libraryScan.set({
        running: true,
        phase: was?.running === true ? was.phase : 'idle',
        done: was?.running === true ? was.done : 0,
        total: was?.running === true ? was.total : 0,
        started_at: was?.started_at ?? null,
        finished_at: null,
    })
    stopAsking()
    asked += 1
    timer = window.setTimeout(() => void look(), SCAN_POLL_MS)
}

/** Read every folder again. False when a scan was already running, which is then the one shown. */
export async function rescan(): Promise<boolean> {
    const answer = await library.scan()
    scanRequested()
    return answer.started
}
