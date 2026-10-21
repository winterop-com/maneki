import { Check, Clapperboard, Unplug } from 'lucide-react'
import { useState } from 'react'

import { library } from '@/lib/api'
import { NOT_CONNECTED_LABEL } from '@/lib/library'
import { cn } from '@/lib/utils'

/**
 * The mark on anything with no connected source.
 *
 * A DISCONNECTED ITEM IS KEPT, AND DRAWN. Its volume may be on a shelf; the poster, the progress
 * and the metadata are all still here, so the card stays in the grid with this on it rather than
 * disappearing until the disk is plugged in again. The label is the tooltip and the name.
 */
export function NotConnectedMark({ className }: { className?: string }) {
    return (
        <span
            role="img"
            aria-label={NOT_CONNECTED_LABEL}
            title={NOT_CONNECTED_LABEL}
            className={cn(
                'inline-flex size-6 shrink-0 items-center justify-center rounded-full bg-background/85 text-muted-foreground',
                className,
            )}
        >
            <Unplug className="size-3.5" aria-hidden />
        </span>
    )
}

/** Watched to the end. */
export function WatchedMark({ className }: { className?: string }) {
    return (
        <span
            role="img"
            aria-label="Watched"
            title="Watched"
            className={cn(
                'inline-flex size-6 shrink-0 items-center justify-center rounded-full bg-primary text-primary-foreground',
                className,
            )}
        >
            <Check className="size-3.5" aria-hidden />
        </span>
    )
}

/** How far through, as a bar. The folder browser's meter. */
export function Meter({ ratio, className }: { ratio: number; className?: string }) {
    return (
        <span className={cn('block h-1 w-full rounded-sm bg-muted', className)} role="presentation">
            <span
                className="block h-full rounded-sm bg-primary"
                style={{ width: `${String(Math.round(ratio * 100))}%` }}
            />
        </span>
    )
}

/**
 * Artwork, or the shape it would have.
 *
 * Unmatched items and a server without provider keys have no art at all, and art whose file went
 * away answers an error: both draw the same quiet placeholder at the same size, so a grid of
 * mixed cards stays one grid.
 */
export function Artwork({
    path,
    size,
    className,
    alt = '',
}: {
    path: string | null
    size: 'grid' | 'detail'
    className?: string
    alt?: string
}) {
    const [failed, setFailed] = useState<string | null>(null)
    if (path === null || failed === path) {
        return (
            <span className={cn('flex items-center justify-center bg-muted', className)} aria-hidden>
                <Clapperboard className="size-8 text-faint" />
            </span>
        )
    }
    return (
        <img
            src={library.artworkUrl(path, size)}
            alt={alt}
            loading="lazy"
            decoding="async"
            onError={() => setFailed(path)}
            className={cn('bg-muted object-cover', className)}
        />
    )
}

export function LibraryNotice({ children }: { children: React.ReactNode }) {
    return (
        <div className="flex flex-1 items-center justify-center p-8">
            <div className="max-w-prose text-center text-sm text-muted-foreground">{children}</div>
        </div>
    )
}
