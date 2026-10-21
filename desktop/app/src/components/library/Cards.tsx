import { Link } from 'react-router'

import { Artwork, Meter, NotConnectedMark, WatchedMark } from '@/components/library/Marks'
import { clock } from '@/lib/format'
import { cardHref, episodeCode, seasonHref, watchedRatio } from '@/lib/library'
import type { LibraryEpisodeCard, LibraryItemCard, LibrarySeasonCard } from '@/lib/types'
import { cn } from '@/lib/utils'
import { started } from '@/lib/video'

/**
 * Off-screen cards cost nothing to lay out: a movies grid of five thousand stays a scroll, not a
 * reflow. The intrinsic size is roughly one card, so the scrollbar does not jump as rows render.
 */
const OFFSCREEN_CHEAP = '[content-visibility:auto] [contain-intrinsic-size:auto_320px]'

/** A movie or a series: its poster, its name and year, and what this account has seen of it. */
export function PosterCard({ card, className }: { card: LibraryItemCard; className?: string }) {
    const unwatched = card.kind === 'series' ? card.unwatched_count : undefined
    return (
        <Link
            to={cardHref(card)}
            className={cn('row-hover block rounded-lg p-2 text-left text-sm', OFFSCREEN_CHEAP, className)}
        >
            <span className="relative block">
                <Artwork
                    path={card.poster_url}
                    size="grid"
                    className={cn('aspect-[2/3] w-full rounded-md', !card.connected && 'opacity-60')}
                />
                <span className="absolute top-1.5 right-1.5 flex gap-1">
                    {card.progress?.finished === true && <WatchedMark />}
                    {!card.connected && <NotConnectedMark />}
                </span>
                {started(card.progress) && (
                    <Meter
                        ratio={watchedRatio(card.progress)}
                        className="absolute inset-x-1.5 bottom-1.5 w-auto"
                    />
                )}
            </span>
            <span className="mt-2 block truncate font-medium" title={card.title}>
                {card.title}
            </span>
            <span className="block truncate text-xs text-muted-foreground">
                {[
                    card.year === null ? null : String(card.year),
                    unwatched === undefined || unwatched === 0 ? null : `${String(unwatched)} unwatched`,
                ]
                    .filter((part) => part !== null)
                    .join(' · ') || '\u00a0'}
            </span>
        </Link>
    )
}

/** An episode as a 16:9 tile in a row: the still, the show, which episode. */
export function EpisodeTile({ card, className }: { card: LibraryEpisodeCard; className?: string }) {
    return (
        <Link
            to={cardHref(card)}
            className={cn('row-hover block rounded-lg p-2 text-left text-sm', className)}
        >
            <span className="relative block">
                <Artwork
                    path={card.still_url}
                    size="grid"
                    className={cn('aspect-video w-full rounded-md', !card.connected && 'opacity-60')}
                />
                <span className="absolute top-1.5 right-1.5 flex gap-1">
                    {card.progress?.finished === true && <WatchedMark />}
                    {!card.connected && <NotConnectedMark />}
                </span>
                {started(card.progress) && (
                    <Meter
                        ratio={watchedRatio(card.progress, card.runtime_s)}
                        className="absolute inset-x-1.5 bottom-1.5 w-auto"
                    />
                )}
            </span>
            <span className="mt-2 block truncate font-medium" title={card.series_title}>
                {card.series_title}
            </span>
            <span className="block truncate text-xs text-muted-foreground" title={card.title}>
                <span className="font-mono">{episodeCode(card.season_no, card.episode_no)}</span> {card.title}
            </span>
        </Link>
    )
}

/** An episode as a line of a season: still, number, name, air date, length, where it stands. */
export function EpisodeRow({ card, showSeries = false }: { card: LibraryEpisodeCard; showSeries?: boolean }) {
    const finished = card.progress?.finished === true
    return (
        <Link
            to={cardHref(card)}
            className="row-hover flex min-h-finger items-center gap-3 rounded-lg p-2 text-sm [contain-intrinsic-size:auto_96px] [content-visibility:auto]"
        >
            <span className="relative w-28 shrink-0 sm:w-40">
                <Artwork
                    path={card.still_url}
                    size="grid"
                    className={cn('aspect-video w-full rounded-md', !card.connected && 'opacity-60')}
                />
                {started(card.progress) && (
                    <Meter
                        ratio={watchedRatio(card.progress, card.runtime_s)}
                        className="absolute inset-x-1 bottom-1 w-auto"
                    />
                )}
            </span>
            <span className="min-w-0 flex-1">
                {showSeries && (
                    <span className="block truncate text-xs text-muted-foreground">{card.series_title}</span>
                )}
                <span className="block truncate font-medium" title={card.title}>
                    <span className="font-mono text-muted-foreground">
                        {episodeCode(card.season_no, card.episode_no)}
                    </span>{' '}
                    {card.title}
                </span>
                <span className="mt-0.5 flex flex-wrap items-center gap-x-2 text-xs text-muted-foreground">
                    {card.air_date !== null && <span>{card.air_date}</span>}
                    {card.runtime_s !== null && <span className="font-mono">{clock(card.runtime_s)}</span>}
                    {finished && <span>Watched</span>}
                </span>
            </span>
            <span className="flex shrink-0 gap-1">
                {finished && <WatchedMark />}
                {!card.connected && <NotConnectedMark />}
            </span>
        </Link>
    )
}

/** One season of a series: its poster, how many episodes, how many seen. */
export function SeasonTile({ season }: { season: LibrarySeasonCard }) {
    const connected = season.connected_count > 0
    const all = season.episode_count > 0 && season.watched_count >= season.episode_count
    return (
        <Link
            to={seasonHref(season.series_id, season.season_no)}
            className="row-hover block rounded-lg p-2 text-left text-sm"
        >
            <span className="relative block">
                <Artwork
                    path={season.poster_url}
                    size="grid"
                    className={cn('aspect-[2/3] w-full rounded-md', !connected && 'opacity-60')}
                />
                <span className="absolute top-1.5 right-1.5 flex gap-1">
                    {all && <WatchedMark />}
                    {!connected && <NotConnectedMark />}
                </span>
                {season.watched_count > 0 && !all && (
                    <Meter
                        ratio={season.watched_count / Math.max(1, season.episode_count)}
                        className="absolute inset-x-1.5 bottom-1.5 w-auto"
                    />
                )}
            </span>
            <span className="mt-2 block truncate font-medium" title={season.title}>
                {season.title}
            </span>
            <span className="block truncate text-xs text-muted-foreground">
                {season.episode_count} {season.episode_count === 1 ? 'episode' : 'episodes'}
                {season.watched_count > 0 ? ` · ${String(season.watched_count)} watched` : ''}
            </span>
        </Link>
    )
}
