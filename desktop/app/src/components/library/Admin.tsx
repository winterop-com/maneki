import { Clapperboard, Search, Wrench } from 'lucide-react'
import { useCallback, useEffect, useState, type FormEvent } from 'react'
import { useNavigate } from 'react-router'

import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import {
    Dialog,
    DialogContent,
    DialogDescription,
    DialogFooter,
    DialogHeader,
    DialogTitle,
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { useStore } from '@/hooks/use-store'
import { library } from '@/lib/api'
import { setDialogOpen } from '@/lib/dialogs'
import {
    applyMatch,
    clearMatch,
    matchStateLabel,
    matchTarget,
    yearOf,
    type MatchOutcome,
    type MatchTarget,
} from '@/lib/library-admin'
import { isAdmin, sessionStore } from '@/lib/session'
import type { LibraryItemDetail, LibraryMatchCandidate } from '@/lib/types'
import { cn } from '@/lib/utils'

export const FIX_MATCH_LABEL = 'Fix match'

/**
 * Hold the library flag in `lib/dialogs` while one of the admin dialogs is standing, so a bare
 * key typed into one of its fields is the field's. Only an open dialog writes it.
 */
export function useStandingDialog(open: boolean): void {
    useEffect(() => {
        if (!open) return
        setDialogOpen('library', true)
        return () => {
            setDialogOpen('library', false)
        }
    }, [open])
}

/**
 * The detail a page draws after a fix match, and what it does when one lands.
 *
 * The page's own item comes back with the answer and is drawn from it; a match that merged it into
 * an item that already had that title goes to the survivor, because this one is gone. An episode's
 * fix is its series', so the episode is read again for the series' new name.
 */
export function useRematch(id: number): {
    replaced: LibraryItemDetail | null
    onMatched: (outcome: MatchOutcome, target: MatchTarget) => void
} {
    const [replaced, setReplaced] = useState<LibraryItemDetail | null>(null)
    const navigate = useNavigate()
    const onMatched = useCallback(
        (outcome: MatchOutcome, target: MatchTarget) => {
            if (target.parent) {
                library.item(id).then(setReplaced, () => {
                    // The series changed and the episode did not say so: what is drawn stays.
                })
                return
            }
            if (outcome.moved !== null) {
                void navigate(outcome.moved, { replace: true })
                return
            }
            setReplaced(outcome.detail)
        },
        [id, navigate],
    )
    return { replaced, onMatched }
}

/**
 * How this item was matched, and Fix match. Drawn for an admin only; nothing for anybody else.
 *
 * On an episode the fix is its series': an episode is matched through the show it is in.
 */
export function MatchAdmin({
    detail,
    onMatched,
}: {
    detail: LibraryItemDetail
    onMatched: (outcome: MatchOutcome, target: MatchTarget) => void
}) {
    const admin = isAdmin(useStore(sessionStore))
    const [open, setOpen] = useState(false)
    const target = matchTarget(detail)
    if (!admin || target === null) return null
    return (
        <div className="mt-2 flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
            {target.matchState !== null && <span>{matchStateLabel(target.matchState)}</span>}
            <Button variant="ghost" size="xs" onClick={() => setOpen(true)}>
                <Wrench aria-hidden />
                {target.parent ? 'Fix series match' : FIX_MATCH_LABEL}
            </Button>
            <FixMatchDialog
                open={open}
                target={target}
                currentId={target.parent ? null : target.kind === 'movie' ? detail.tmdb_id : detail.tvdb_id}
                onMatched={(outcome) => {
                    setOpen(false)
                    onMatched(outcome, target)
                }}
                onClose={() => setOpen(false)}
            />
        </div>
    )
}

function FixMatchDialog({
    open,
    target,
    currentId,
    onMatched,
    onClose,
}: {
    open: boolean
    target: MatchTarget
    /** The provider id the item has now, marked in the list. */
    currentId: number | null
    onMatched: (outcome: MatchOutcome) => void
    onClose: () => void
}) {
    useStandingDialog(open)
    return (
        <Dialog
            open={open}
            onOpenChange={(next) => {
                if (!next) onClose()
            }}
        >
            <DialogContent className="sm:max-w-xl">
                <DialogHeader>
                    <DialogTitle>
                        {target.parent ? `Fix the match of ${target.title}` : FIX_MATCH_LABEL}
                    </DialogTitle>
                    <DialogDescription>
                        Search {target.kind === 'movie' ? 'TMDB' : 'TVDB'} and pick the right{' '}
                        {target.kind === 'movie' ? 'movie' : 'series'}. Its metadata and artwork are fetched
                        again, and a rescan keeps the choice.
                    </DialogDescription>
                </DialogHeader>
                {open && (
                    <FixMatchBody
                        target={target}
                        currentId={currentId}
                        onMatched={onMatched}
                        onClose={onClose}
                    />
                )}
            </DialogContent>
        </Dialog>
    )
}

/** Mounted per opening, so a search and its answers belong to this opening only. */
function FixMatchBody({
    target,
    currentId,
    onMatched,
    onClose,
}: {
    target: MatchTarget
    currentId: number | null
    onMatched: (outcome: MatchOutcome) => void
    onClose: () => void
}) {
    const [title, setTitle] = useState(target.title)
    const [year, setYear] = useState(target.year === null ? '' : String(target.year))
    // The search asked for, and the answer to it: a new object per ask, so asking again is a new search.
    const [asking, setAsking] = useState<{ query: string; year: number | null }>({
        query: target.title,
        year: target.year,
    })
    const [answer, setAnswer] = useState<{
        to: { query: string; year: number | null }
        found: LibraryMatchCandidate[] | null
        refusal: string | null
    } | null>(null)
    const [busy, setBusy] = useState(false)
    const [pickRefusal, setPickRefusal] = useState<string | null>(null)
    const asked = yearOf(year)

    // What the item is called now is the first search: most fixes are one of its neighbours.
    useEffect(() => {
        let live = true
        library.matchSearch(target.kind, asking.query, asking.year).then(
            (found) => {
                if (live) setAnswer({ to: asking, found, refusal: null })
            },
            (error: Error) => {
                if (live) setAnswer({ to: asking, found: null, refusal: error.message })
            },
        )
        return () => {
            live = false
        }
    }, [asking, target.kind])

    const searching = answer?.to !== asking
    // The last answer stays drawn, dimmed, while the next one is asked for.
    const found = answer?.found ?? null
    const refusal = pickRefusal ?? (searching ? null : (answer?.refusal ?? null))

    const submit = (event: FormEvent): void => {
        event.preventDefault()
        if (asked === 'invalid' || title.trim() === '') return
        setPickRefusal(null)
        setAsking({ query: title, year: asked })
    }

    const finish = (work: Promise<MatchOutcome>): void => {
        setBusy(true)
        setPickRefusal(null)
        work.then(onMatched, (error: Error) => {
            setBusy(false)
            setPickRefusal(error.message)
        })
    }

    return (
        <div className="grid min-h-0 gap-3">
            <form onSubmit={submit} className="flex flex-wrap items-start gap-2">
                <Input
                    value={title}
                    onChange={(event) => setTitle(event.target.value)}
                    aria-label="Title"
                    placeholder="Title"
                    className="min-w-0 flex-1 basis-48"
                    autoFocus
                />
                <Input
                    value={year}
                    onChange={(event) => setYear(event.target.value)}
                    aria-label="Year"
                    aria-invalid={asked === 'invalid'}
                    placeholder="Year"
                    inputMode="numeric"
                    className="w-20"
                />
                <Button type="submit" disabled={searching || title.trim() === '' || asked === 'invalid'}>
                    <Search aria-hidden />
                    Search
                </Button>
            </form>
            {asked === 'invalid' && (
                <p className="text-sm text-destructive">A year is four digits, or blank.</p>
            )}
            {refusal !== null && (
                <p role="alert" className="text-sm text-destructive">
                    {refusal}
                </p>
            )}
            <MatchCandidates
                found={found}
                searching={searching}
                busy={busy}
                currentId={currentId}
                onPick={(candidate) => finish(applyMatch(target, candidate))}
            />
            <DialogFooter>
                {!target.parent && target.matchState !== 'unmatched' && (
                    <Button
                        type="button"
                        variant="destructive"
                        disabled={busy}
                        className="sm:mr-auto"
                        onClick={() => finish(clearMatch(target))}
                    >
                        Unmatch
                    </Button>
                )}
                <Button type="button" variant="outline" onClick={onClose}>
                    Cancel
                </Button>
            </DialogFooter>
        </div>
    )
}

/** What the provider offered: a poster, the title and year, and enough of the plot to tell them apart. */
function MatchCandidates({
    found,
    searching,
    busy,
    currentId,
    onPick,
}: {
    found: LibraryMatchCandidate[] | null
    searching: boolean
    busy: boolean
    currentId: number | null
    onPick: (candidate: LibraryMatchCandidate) => void
}) {
    if (found === null) {
        return searching ? <p className="text-sm text-muted-foreground">Searching...</p> : null
    }
    if (found.length === 0) {
        return <p className="text-sm text-muted-foreground">Nothing found. Try another title or no year.</p>
    }
    return (
        <ul
            aria-label="Candidates"
            className={cn('-mx-1 max-h-[55vh] overflow-y-auto', searching && 'opacity-60')}
        >
            {found.map((candidate) => (
                <li key={`${candidate.provider}:${String(candidate.provider_id)}`}>
                    <button
                        type="button"
                        disabled={busy}
                        onClick={() => onPick(candidate)}
                        className="flex w-full gap-3 rounded-md p-1 text-left hover:bg-accent disabled:opacity-50"
                    >
                        {candidate.poster_url !== null ? (
                            <img
                                src={candidate.poster_url}
                                alt=""
                                loading="lazy"
                                decoding="async"
                                referrerPolicy="no-referrer"
                                className="aspect-[2/3] w-14 shrink-0 rounded-sm bg-muted object-cover"
                            />
                        ) : (
                            <span className="flex aspect-[2/3] w-14 shrink-0 items-center justify-center rounded-sm bg-muted">
                                <Clapperboard className="size-5 text-muted-foreground" aria-hidden />
                            </span>
                        )}
                        <span className="min-w-0 flex-1">
                            <span className="flex flex-wrap items-center gap-x-2">
                                <span className="font-medium">{candidate.title}</span>
                                {candidate.year !== null && (
                                    <span className="text-muted-foreground">{candidate.year}</span>
                                )}
                                {candidate.provider_id === currentId && (
                                    <Badge variant="outline">Current</Badge>
                                )}
                            </span>
                            {candidate.overview !== null && candidate.overview !== '' && (
                                <span className="line-clamp-3 text-xs text-muted-foreground">
                                    {candidate.overview}
                                </span>
                            )}
                            <span className="block font-mono text-[0.7rem] text-muted-foreground">
                                {candidate.provider.toUpperCase()} {candidate.provider_id}
                            </span>
                        </span>
                    </button>
                </li>
            ))}
        </ul>
    )
}
