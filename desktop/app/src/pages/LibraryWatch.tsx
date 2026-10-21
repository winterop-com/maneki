import { ChevronLeft, Maximize2, Minimize2, Unplug } from 'lucide-react'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useNavigate, useParams, useSearchParams } from 'react-router'

import { LibraryNotice } from '@/components/library/Marks'
import { Spinner } from '@/components/Spinner'
import { Button, buttonVariants } from '@/components/ui/button'
import { VideoPlayer, type PlayerSubtitle, type VideoHandle } from '@/components/video/VideoPlayer'
import { useStore } from '@/hooks/use-store'
import { library } from '@/lib/api'
import { inDesktopShell } from '@/lib/desktop'
import { clock } from '@/lib/format'
import { episodeCode, idOf, itemHref, libraryWatchHref, playRefusal, sourceFormat } from '@/lib/library'
import { diagnoseFailure, openPlayback, type Playback } from '@/lib/library-playback'
import { claimMediaSession } from '@/lib/media-session'
import { claimMuteKey, claimStageKey, claimTransport, claimVolumeKeys } from '@/lib/screen-keys'
import { clearScreenStatus, setScreenStatus } from '@/lib/screen-status'
import { seeks, type FocusedField } from '@/lib/shortcuts'
import type { LibrarySourceView, VideoSubtitleTrack } from '@/lib/types'
import { cn } from '@/lib/utils'
import { keepsPlace, preferredSubtitles, subtitleLabel } from '@/lib/video'
import { autoplayNext } from '@/lib/watching'
import { FULLSCREEN_LABEL, LEAVE_FULLSCREEN_LABEL, UpNext } from '@/pages/Watch'

/** How often the playhead is read, and how far it moves before the server is told: the WatchPage's. */
const TICK_MS = 1000
const SAVE_EVERY_S = 10

/** Ticks of a playhead stuck while playing before the source is asked whether it is still there. */
const STALL_CHECK_TICKS = 8

/** `/library/watch/:itemId?source=<id>`: one movie or episode, playing. */
export function LibraryWatchPage() {
    const id = idOf(useParams().itemId)
    const [params] = useSearchParams()
    if (id === null) return <LibraryNotice>No such item.</LibraryNotice>
    return <LibraryWatch key={id} itemId={id} requested={idOf(params.get('source'))} />
}

/** A source that went away mid-film, and what else could play. */
interface Disconnect {
    lost: LibrarySourceView
    alternative: LibrarySourceView | null
}

/**
 * The folder browser's player on a library source.
 *
 * THE SAME PIPELINE, A DIFFERENT ADDRESS. The source's HLS manifest goes to the same `VideoPlayer`
 * the folder browser uses, progress is reported on the same cadence -- every ten seconds of
 * movement, on pause, on leaving -- and it is the item's, so a resume holds across sources.
 *
 * A DISK PULLED MID-FILM IS A SENTENCE, NOT A BLACK BOX. When the player fails and the manifest
 * answers 409, the source has gone: the screen says so and offers another connected source of
 * the same item, which opens where this one stopped.
 */
function LibraryWatch({ itemId, requested }: { itemId: number; requested: number | null }) {
    const [playback, setPlayback] = useState<Playback | null>(null)
    const [refusal, setRefusal] = useState<string | null>(null)
    const [source, setSource] = useState<LibrarySourceView | null>(null)
    const [tracks, setTracks] = useState<VideoSubtitleTrack[]>([])
    const [disconnect, setDisconnect] = useState<Disconnect | null>(null)
    const [ended, setEnded] = useState(false)
    const [filled, setFilled] = useState(false)
    const filledNow = useRef(false)
    const player = useRef<VideoHandle | null>(null)
    // The live player, as state: a switch of source mounts a new one, and the start applies to it.
    const [handle, setHandle] = useState<VideoHandle | null>(null)
    const [, setParams] = useSearchParams()
    const navigate = useNavigate()

    // Where to open: the saved place at first, and wherever the last source stopped after a switch.
    const openAt = useRef(0)
    // Where the playhead was last read, and the player whose start has already been applied.
    const at = useRef(0)
    const applied = useRef<VideoHandle | null>(null)
    const moved = useRef(false)
    const savedAt = useRef(0)
    const paused = useRef(true)

    useEffect(() => {
        let live = true
        openPlayback(itemId, requested).then(
            (opened) => {
                if (!live) return
                openAt.current = opened.resumeS
                at.current = opened.resumeS
                setPlayback(opened)
                setSource(opened.source)
            },
            (error: Error) => {
                if (live) setRefusal(error.message)
            },
        )
        return () => {
            live = false
        }
        // The source in the address is read once: a switch changes it without reopening the item.
        // oxlint-disable-next-line react/exhaustive-deps
    }, [itemId])

    const sourceId = source?.id ?? null
    useEffect(() => {
        if (sourceId === null) return
        let live = true
        library.subtitles(sourceId).then(
            (found) => {
                if (live) setTracks(found)
            },
            () => {
                if (live) setTracks([])
            },
        )
        return () => {
            live = false
        }
    }, [sourceId])

    const onReady = useCallback((next: VideoHandle | null) => {
        player.current = next
        setHandle(next)
    }, [])

    /**
     * Open where the viewer is: the saved place first, wherever the last source stopped after a
     * switch. Keyed on the handle rather than on the source, because a switch renders the new
     * source while the old player is still the one coming down, and a seek on that is lost.
     */
    useEffect(() => {
        if (handle === null || applied.current === handle) return
        applied.current = handle
        if (openAt.current <= 0) return
        handle.seekTo(openAt.current)
        moved.current = true
        at.current = openAt.current
    }, [handle])

    const detail = playback?.detail ?? null
    const durationS = source?.duration_s ?? detail?.runtime_s ?? null
    const save = useCallback(
        (positionS: number, finished = false) => {
            if (sourceId === null || !keepsPlace(positionS, finished, moved.current)) return
            savedAt.current = positionS
            // The contract's body has no `finished`: the end is reported as the whole length.
            library
                .saveProgress(itemId, {
                    position_s: finished && durationS !== null ? durationS : positionS,
                    duration_s: durationS,
                    source_id: sourceId,
                })
                .catch(() => {
                    // A lost report is one the next tick makes again.
                })
        },
        [durationS, itemId, sourceId],
    )

    /**
     * Whether the source is still there, asked when the player fails and when it stops moving.
     *
     * The HLS engine does not always fail outright when segments start answering 409: with one
     * playlist it retries, and what is on screen is a spinner that would still be there in an
     * hour. So a playhead that has not moved for `STALL_CHECK_TICKS` while playing asks too.
     */
    const checkSource = useCallback(() => {
        if (sourceId === null || source === null) return
        void diagnoseFailure(itemId, sourceId).then((failure) => {
            if (failure.kind !== 'disconnected') return
            if (failure.detail !== null) {
                const fresh = failure.detail
                setPlayback((was) => (was === null ? was : { ...was, detail: fresh }))
            }
            setDisconnect({ lost: source, alternative: failure.alternative })
        })
    }, [itemId, source, sourceId])

    useEffect(() => {
        let stuck = 0
        const tick = setInterval(() => {
            const reading = player.current?.sample() ?? null
            if (reading === null) return
            const now = player.current?.positionS() ?? 0
            stuck = !reading.paused && reading.readyState < 3 && now === at.current ? stuck + 1 : 0
            if (stuck === STALL_CHECK_TICKS) checkSource()
            at.current = now
            if (now > 0) moved.current = true
            if (reading.paused && !paused.current) save(now)
            paused.current = reading.paused
            if (!reading.paused && Math.abs(now - savedAt.current) >= SAVE_EVERY_S) save(now)
        }, TICK_MS)
        return () => {
            clearInterval(tick)
        }
    }, [checkSource, save])

    useEffect(() => {
        const keep = (): void => save(at.current)
        window.addEventListener('pagehide', keep)
        return () => {
            window.removeEventListener('pagehide', keep)
            keep()
        }
    }, [save])

    const onEnded = useCallback(() => {
        save(at.current, true)
        setEnded(true)
    }, [save])

    const switchTo = useCallback(
        (next: LibrarySourceView) => {
            save(at.current)
            openAt.current = at.current
            setDisconnect(null)
            setSource(next)
            setParams({ source: String(next.id) }, { replace: true })
        },
        [save, setParams],
    )

    const onFilled = useCallback((on: boolean) => {
        filledNow.current = on
        setFilled(on)
    }, [])
    const fullscreen = useCallback(() => {
        player.current?.toggleFullscreen()
    }, [])
    const mute = useCallback(() => {
        player.current?.toggleMute()
    }, [])
    useEffect(() => claimStageKey(fullscreen), [fullscreen])
    useEffect(() => claimMuteKey(mute), [mute])
    useEffect(
        () =>
            claimVolumeKeys((step) => {
                player.current?.nudgeVolume(step)
            }),
        [],
    )

    const next = detail?.next_episode ?? null
    const nextId = next !== null && next.connected ? next.id : null
    const playNext = useCallback(() => {
        if (nextId !== null) void navigate(libraryWatchHref(nextId))
    }, [navigate, nextId])
    useEffect(
        () =>
            claimTransport({
                play: () => player.current?.togglePlay(),
                next: nextId === null ? null : playNext,
                previous: null,
            }),
        [nextId, playNext],
    )

    // The arrows seek and Escape leaves a shell's full screen, read before video.js swallows them.
    useEffect(() => {
        const onKeyDown = (event: KeyboardEvent): void => {
            if (event.key === 'Escape' && filledNow.current) {
                event.preventDefault()
                event.stopPropagation()
                player.current?.toggleFullscreen()
                return
            }
            const element = document.activeElement
            const focused: FocusedField | null =
                element instanceof HTMLElement
                    ? {
                          tagName: element.tagName,
                          isContentEditable: element.isContentEditable,
                          role: element.getAttribute('role'),
                      }
                    : null
            const seek = seeks(
                { key: event.key, ctrlKey: event.ctrlKey, metaKey: event.metaKey, altKey: event.altKey },
                focused,
            )
            if (seek === null) return
            event.preventDefault()
            event.stopPropagation()
            player.current?.seekBy(seek)
        }
        window.addEventListener('keydown', onKeyDown, true)
        return () => {
            window.removeEventListener('keydown', onKeyDown, true)
        }
    }, [])

    const title =
        detail === null
            ? null
            : detail.kind === 'episode'
              ? `${detail.series?.title ?? ''} ${episodeCode(detail.season_no, detail.episode_no)} ${detail.title}`.trim()
              : detail.title
    useEffect(() => {
        setScreenStatus({ note: null, tone: 'quiet', identifier: title })
    }, [title])
    useEffect(() => clearScreenStatus, [])

    const artwork = detail?.still_url ?? detail?.poster_url ?? null
    useEffect(() => {
        if (title === null) return
        return claimMediaSession({
            title,
            artwork: artwork === null ? null : library.artworkUrl(artwork, 'grid'),
            play: () => {
                if (player.current?.sample()?.paused !== false) player.current?.togglePlay()
            },
            pause: () => {
                if (player.current?.sample()?.paused === false) player.current?.togglePlay()
            },
            playing: () => player.current?.sample()?.paused === false,
        })
    }, [artwork, title])

    const subtitles = useMemo<PlayerSubtitle[]>(
        () =>
            sourceId === null
                ? []
                : preferredSubtitles(tracks).map((track) => ({
                      label: subtitleLabel(track.track_id, track.lang, track.label),
                      src: library.subtitleUrl(sourceId, track.track_id),
                      lang: track.lang === 'und' ? '' : track.lang,
                      default: track.default,
                  })),
        [sourceId, tracks],
    )
    const autoplay = useStore(autoplayNext)

    if (refusal !== null) return <LibraryNotice>{refusal}</LibraryNotice>
    if (playback === null || detail === null) return <Spinner label="Opening" />

    const meta = [
        durationS === null ? null : clock(durationS),
        source === null ? null : sourceFormat(source),
        source?.folder_name ?? null,
    ].filter((fact) => fact !== null && fact !== '')

    return (
        <div className="relative flex min-h-0 flex-1 flex-col">
            <div className="flex shrink-0 items-center gap-2 p-2">
                <Link
                    to={itemHref(itemId)}
                    aria-label="Back to the details"
                    className={cn(
                        buttonVariants({ variant: 'ghost', size: 'sm' }),
                        'min-h-finger md:min-h-0',
                    )}
                >
                    <ChevronLeft className="size-4" aria-hidden />
                </Link>
                <div className="min-w-0 flex-1">
                    <h1 className="truncate text-base">{title}</h1>
                    {meta.length > 0 && (
                        <p className="truncate text-xs text-muted-foreground">{meta.join(' · ')}</p>
                    )}
                </div>
                <Button
                    variant={filled ? 'default' : 'outline'}
                    size="sm"
                    className="min-h-finger md:min-h-0"
                    aria-pressed={filled}
                    aria-label={filled ? LEAVE_FULLSCREEN_LABEL : FULLSCREEN_LABEL}
                    onClick={fullscreen}
                    disabled={source === null}
                >
                    {filled ? (
                        <Minimize2 className="size-4" aria-hidden />
                    ) : (
                        <Maximize2 className="size-4" aria-hidden />
                    )}
                </Button>
            </div>
            <div
                className={
                    filled && inDesktopShell()
                        ? 'fixed inset-0 z-[60] flex flex-col bg-black'
                        : 'relative flex min-h-0 min-w-0 flex-1 flex-col'
                }
            >
                {source === null ? (
                    <LibraryNotice>
                        <p>{playRefusal(detail) ?? 'Nothing to play.'}</p>
                        <Link
                            to={itemHref(itemId)}
                            className="mt-2 inline-block text-primary-ink hover:underline"
                        >
                            Back to the details
                        </Link>
                    </LibraryNotice>
                ) : (
                    <VideoPlayer
                        key={source.id}
                        src={library.hlsUrl(source.id)}
                        kind="hls"
                        poster={
                            detail.backdrop_url === null
                                ? undefined
                                : library.artworkUrl(detail.backdrop_url, 'detail')
                        }
                        subtitles={subtitles}
                        autoplay
                        onEnded={onEnded}
                        onError={checkSource}
                        onFullscreenChange={onFilled}
                        onReady={onReady}
                    />
                )}
                {disconnect !== null && (
                    <SourceLost
                        disconnect={disconnect}
                        detailHref={itemHref(itemId)}
                        onSwitch={() => {
                            if (disconnect.alternative !== null) switchTo(disconnect.alternative)
                        }}
                    />
                )}
                {ended && disconnect === null && next !== null && nextId !== null && (
                    <UpNext
                        title={`${episodeCode(next.season_no, next.episode_no)} ${next.title}`}
                        countdown={autoplay}
                        onPlay={playNext}
                        onDismiss={() => setEnded(false)}
                    />
                )}
            </div>
        </div>
    )
}

/** Over the picture when its source went away: what happened, and what can play instead. */
function SourceLost({
    disconnect,
    detailHref,
    onSwitch,
}: {
    disconnect: Disconnect
    detailHref: string
    onSwitch: () => void
}) {
    const { lost, alternative } = disconnect
    return (
        <div
            role="alert"
            className="absolute inset-0 z-10 flex items-center justify-center bg-background/85 p-4"
        >
            <div className="w-full max-w-sm rounded-lg border bg-card p-4">
                <p className="flex items-center gap-2 text-sm font-medium">
                    <Unplug className="size-4 shrink-0" aria-hidden />
                    Source disconnected
                </p>
                <p className="mt-1 text-sm text-muted-foreground">
                    {lost.file_name} in {lost.folder_name} is no longer available.
                </p>
                {alternative !== null && (
                    <p className="mt-2 text-sm">
                        Another copy is connected: {alternative.file_name} in {alternative.folder_name}.
                    </p>
                )}
                <div className="mt-3 flex flex-wrap items-center gap-2">
                    {alternative !== null && (
                        <Button size="sm" onClick={onSwitch}>
                            Play the other copy
                        </Button>
                    )}
                    <Link to={detailHref} className={buttonVariants({ size: 'sm', variant: 'outline' })}>
                        Back to the details
                    </Link>
                </div>
            </div>
        </div>
    )
}
