import { CircleCheck, FileX, Play, Unplug, type LucideIcon } from 'lucide-react'
import { useState } from 'react'
import { Link, Navigate, useParams } from 'react-router'

import { MatchAdmin, useRematch } from '@/components/library/Admin'
import { EpisodeRow } from '@/components/library/Cards'
import { Hero } from '@/components/library/Hero'
import { LibraryNotice } from '@/components/library/Marks'
import { Spinner } from '@/components/Spinner'
import { Badge } from '@/components/ui/badge'
import { Button, buttonVariants } from '@/components/ui/button'
import { useAnswer } from '@/hooks/use-answer'
import { library } from '@/lib/api'
import { clock } from '@/lib/format'
import {
    chooseSource,
    episodeCode,
    idOf,
    libraryWatchHref,
    playRefusal,
    seasonHref,
    seriesHref,
    sourceFormat,
    sourceStateLabel,
} from '@/lib/library'
import type { MatchOutcome, MatchTarget } from '@/lib/library-admin'
import type { LibraryCredit, LibraryItemDetail, LibrarySourceState, LibrarySourceView } from '@/lib/types'
import { cn } from '@/lib/utils'
import { fileSize, resumeAt } from '@/lib/video'

/** `/library/item/:itemId`: one movie or one episode. */
export function LibraryItemPage() {
    const id = idOf(useParams().itemId)
    if (id === null) return <LibraryNotice>No such item.</LibraryNotice>
    return <Item key={id} id={id} />
}

function Item({ id }: { id: number }) {
    const detail = useAnswer(`item:${String(id)}`, () => library.item(id))
    const [picked, setPicked] = useState<number | null>(null)
    const { replaced, onMatched } = useRematch(id)
    if (detail.refusal !== null) return <LibraryNotice>{detail.refusal}</LibraryNotice>
    if (detail.value === null) return <Spinner label="Loading" />
    const found = replaced ?? detail.value
    // A series or a season has its own page; an address that names one by item id goes there.
    if (found.kind === 'series') return <Navigate to={seriesHref(found.id)} replace />
    if (found.kind === 'season' && found.series !== null && found.season_no !== null) {
        return <Navigate to={seasonHref(found.series.id, found.season_no)} replace />
    }
    return <ItemDetail detail={found} picked={picked} onPick={setPicked} onMatched={onMatched} />
}

/**
 * What a movie or an episode is, what it plays from, and the Play that starts it.
 *
 * NOT CONNECTED IS STILL A PAGE. Every fact the library holds is drawn whether or not a source is
 * there; Play is disabled with the reason beside it, and the sources say which folder each one is
 * waiting on.
 */
export function ItemDetail({
    detail,
    picked,
    onPick,
    onMatched,
}: {
    detail: LibraryItemDetail
    /** The source somebody chose here, or null for the server's default. */
    picked: number | null
    onPick: (sourceId: number) => void
    /** A fix match landed; the admin's control is drawn only when this is given. */
    onMatched?: (outcome: MatchOutcome, target: MatchTarget) => void
}) {
    const source = chooseSource(detail, picked)
    const refusal = playRefusal(detail)
    const resume = resumeAt(detail.progress)
    const episode = detail.kind === 'episode'

    const above =
        episode && detail.series !== null ? (
            <p className="flex flex-wrap items-center gap-x-2 text-sm text-muted-foreground">
                <Link to={seriesHref(detail.series.id)} className="text-primary-ink hover:underline">
                    {detail.series.title}
                </Link>
                {detail.season !== null && (
                    <Link
                        to={seasonHref(detail.series.id, detail.season.season_no)}
                        className="text-primary-ink hover:underline"
                    >
                        Season {detail.season.season_no}
                    </Link>
                )}
                <span className="font-mono">{episodeCode(detail.season_no, detail.episode_no)}</span>
                {detail.air_date !== null && <span>{detail.air_date}</span>}
            </p>
        ) : undefined

    const play =
        source !== null ? (
            <Link
                to={libraryWatchHref(detail.id, source.id)}
                className={cn(buttonVariants({ size: 'lg' }), 'min-h-finger px-4')}
            >
                <Play className="size-4 fill-current" aria-hidden />
                {resume > 0 ? `Resume from ${clock(resume)}` : 'Play'}
            </Link>
        ) : (
            <div className="flex flex-col items-start gap-1">
                <Button size="lg" disabled aria-describedby="play-refusal" className="min-h-finger px-4">
                    <Play className="size-4" aria-hidden />
                    Play
                </Button>
                <p id="play-refusal" className="text-sm text-muted-foreground">
                    {refusal}
                </p>
            </div>
        )
    const actions = (
        <>
            {play}
            {onMatched !== undefined && <MatchAdmin detail={detail} onMatched={onMatched} />}
        </>
    )

    return (
        <div className="flex flex-col gap-6 pb-6">
            <Hero detail={detail} art={episode ? 'still' : 'poster'} above={above} actions={actions} />
            <Credits credits={detail.credits} />
            <Sources sources={detail.sources} chosen={source?.id ?? null} onPick={onPick} />
            {detail.next_episode !== null && (
                <section aria-label="Next episode" className="px-2">
                    <h2 className="px-2 text-sm font-medium">Next episode</h2>
                    <EpisodeRow card={detail.next_episode} />
                </section>
            )}
        </div>
    )
}

/** The cast as a row of faces, the crew as one line. */
function Credits({ credits }: { credits: LibraryCredit[] }) {
    const cast = credits.filter((credit) => credit.role === 'cast')
    const crew = (['director', 'writer'] as const)
        .map((role) => {
            const names = credits.filter((credit) => credit.role === role).map((credit) => credit.person)
            if (names.length === 0) return null
            return `${role === 'director' ? 'Directed by' : 'Written by'} ${names.join(', ')}`
        })
        .filter((line) => line !== null)
    if (cast.length === 0 && crew.length === 0) return null
    return (
        <section aria-label="Cast and crew" className="flex flex-col gap-2">
            {crew.length > 0 && <p className="px-4 text-sm text-muted-foreground">{crew.join(' · ')}</p>}
            {cast.length > 0 && (
                <ul className="flex snap-x gap-3 overflow-x-auto px-4 pb-1">
                    {cast.map((credit) => (
                        <li
                            key={`${credit.person}/${credit.character ?? ''}`}
                            className="w-20 shrink-0 snap-start text-center text-xs"
                        >
                            {credit.profile_url === null ? (
                                <span
                                    className="mx-auto flex size-16 items-center justify-center rounded-full bg-muted text-sm font-medium text-muted-foreground"
                                    aria-hidden
                                >
                                    {initials(credit.person)}
                                </span>
                            ) : (
                                <img
                                    src={library.artworkUrl(credit.profile_url, 'grid')}
                                    alt=""
                                    loading="lazy"
                                    decoding="async"
                                    className="mx-auto size-16 rounded-full bg-muted object-cover"
                                />
                            )}
                            <span className="mt-1 block truncate font-medium" title={credit.person}>
                                {credit.person}
                            </span>
                            {credit.character !== null && (
                                <span
                                    className="block truncate text-muted-foreground"
                                    title={credit.character}
                                >
                                    {credit.character}
                                </span>
                            )}
                        </li>
                    ))}
                </ul>
            )}
        </section>
    )
}

/** `Ana de Armas` as `AA`, for a face the provider has no photo of. */
function initials(name: string): string {
    return name
        .split(/\s+/)
        .filter((word) => word !== '')
        .map((word) => word[0]?.toUpperCase() ?? '')
        .slice(0, 2)
        .join('')
}

const STATE_ICON: Record<LibrarySourceState, LucideIcon> = {
    connected: CircleCheck,
    missing: FileX,
    offline: Unplug,
}

/**
 * Every file the item plays from: where it is, what it is, and whether it is there.
 *
 * With more than one connected, each connected row is a choice, and the chosen one is what Play
 * starts. The default is the server's pick of the best connected one and says so.
 */
function Sources({
    sources,
    chosen,
    onPick,
}: {
    sources: LibrarySourceView[]
    chosen: number | null
    onPick: (sourceId: number) => void
}) {
    if (sources.length === 0) return null
    const choosable = sources.filter((source) => source.state === 'connected').length > 1
    return (
        <section aria-label="Sources" className="px-2">
            <h2 className="px-2 text-sm font-medium">{sources.length === 1 ? 'Source' : 'Sources'}</h2>
            <ul className="mt-1 flex flex-col gap-1">
                {sources.map((source) => {
                    const Icon = STATE_ICON[source.state]
                    const connected = source.state === 'connected'
                    const facts = [
                        sourceFormat(source),
                        fileSize(source.size),
                        source.duration_s === null ? null : clock(source.duration_s),
                    ].filter((fact) => fact !== null && fact !== '')
                    return (
                        <li key={source.id}>
                            <label
                                className={cn(
                                    'flex min-h-finger items-start gap-3 rounded-lg border p-2 text-sm',
                                    choosable && connected && 'row-hover cursor-pointer',
                                    chosen === source.id && 'border-primary',
                                    !connected && 'text-muted-foreground',
                                )}
                            >
                                {choosable && (
                                    <input
                                        type="radio"
                                        name="source"
                                        className="mt-1 accent-primary"
                                        checked={chosen === source.id}
                                        disabled={!connected}
                                        onChange={() => onPick(source.id)}
                                        aria-label={`Play from ${source.file_name}`}
                                    />
                                )}
                                <Icon
                                    className={cn('mt-0.5 size-4 shrink-0', connected && 'text-primary')}
                                    role="img"
                                    aria-label={sourceStateLabel(source.state)}
                                />
                                <span className="min-w-0 flex-1">
                                    <span className="flex flex-wrap items-center gap-2">
                                        <span className="truncate font-medium" title={source.file_name}>
                                            {source.file_name}
                                        </span>
                                        {source.is_default && <Badge variant="secondary">Default</Badge>}
                                    </span>
                                    <span className="block truncate text-xs text-muted-foreground">
                                        {source.folder_name}
                                        {connected ? '' : ` · ${sourceStateLabel(source.state)}`}
                                    </span>
                                    {facts.length > 0 && (
                                        <span className="block text-xs text-muted-foreground">
                                            {facts.join(' · ')}
                                        </span>
                                    )}
                                </span>
                            </label>
                        </li>
                    )
                })}
            </ul>
        </section>
    )
}
