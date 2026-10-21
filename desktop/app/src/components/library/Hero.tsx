import { Artwork, NotConnectedMark } from '@/components/library/Marks'
import { Badge } from '@/components/ui/badge'
import { library } from '@/lib/api'
import { factsOf } from '@/lib/library'
import type { LibraryItemDetail } from '@/lib/types'
import { cn } from '@/lib/utils'

/**
 * The top of a movie, an episode or a series: the backdrop behind, the art beside the words.
 *
 * On a phone the art and the words stack, the backdrop is a band rather than a wall, and the
 * actions sit under the title where a thumb reaches them.
 */
export function Hero({
    detail,
    art,
    above,
    actions,
}: {
    detail: LibraryItemDetail
    /** A poster for a movie or a series; the still for an episode. */
    art: 'poster' | 'still'
    /** Parent links over the title: the series and the season an episode is in. */
    above?: React.ReactNode
    /** Play, and anything else that acts on this item. */
    actions?: React.ReactNode
}) {
    const facts = factsOf(detail)
    const backdrop = detail.backdrop_url ?? (art === 'still' ? null : detail.still_url)
    return (
        <section className="relative">
            {backdrop !== null && (
                <div className="absolute inset-x-0 top-0 h-48 overflow-hidden sm:h-80" aria-hidden>
                    <img
                        src={library.artworkUrl(backdrop, 'detail')}
                        alt=""
                        decoding="async"
                        className="h-full w-full object-cover opacity-50"
                    />
                    <div className="absolute inset-0 bg-gradient-to-b from-background/30 via-background/70 to-background" />
                </div>
            )}
            <div
                className={cn(
                    'relative flex flex-col gap-4 p-4 sm:flex-row sm:items-end',
                    backdrop !== null && 'pt-24 sm:pt-40',
                )}
            >
                <Artwork
                    path={art === 'poster' ? detail.poster_url : (detail.still_url ?? detail.poster_url)}
                    size="detail"
                    alt={detail.title}
                    className={cn(
                        'shrink-0 rounded-lg shadow-md',
                        art === 'poster' ? 'aspect-[2/3] w-32 sm:w-44' : 'aspect-video w-full sm:w-80',
                    )}
                />
                <div className="min-w-0 flex-1">
                    {above}
                    <h1 className="flex items-center gap-2 text-xl font-semibold sm:text-2xl">
                        <span className="min-w-0">{detail.title}</span>
                        {!detail.connected && <NotConnectedMark />}
                    </h1>
                    {detail.original_title !== null && detail.original_title !== detail.title && (
                        <p className="text-sm text-muted-foreground">{detail.original_title}</p>
                    )}
                    {facts.length > 0 && (
                        <p className="mt-1 text-sm text-muted-foreground">{facts.join(' · ')}</p>
                    )}
                    {detail.genres.length > 0 && (
                        <ul className="mt-2 flex flex-wrap gap-1" aria-label="Genres">
                            {detail.genres.map((genre) => (
                                <li key={genre}>
                                    <Badge variant="outline">{genre}</Badge>
                                </li>
                            ))}
                        </ul>
                    )}
                    {actions !== undefined && <div className="mt-3">{actions}</div>}
                </div>
            </div>
            {detail.overview !== null && detail.overview !== '' && (
                <p className="max-w-prose px-4 text-sm leading-relaxed">{detail.overview}</p>
            )}
        </section>
    )
}
