import { LoaderCircle, Search } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { NavLink, useLocation, useNavigate, useSearchParams } from 'react-router'

import { Input } from '@/components/ui/input'
import { library } from '@/lib/api'
import { LIBRARY_HOME, gridHref, scanIndicator, searchHref } from '@/lib/library'
import type { LibraryScanStatus } from '@/lib/types'
import { cn } from '@/lib/utils'

/** How often `/status` is asked while a scan runs. Once it has stopped, it is not asked again. */
const SCAN_POLL_MS = 2000

/** How long after the last keystroke a search is run. */
const SEARCH_DEBOUNCE_MS = 250

const SECTIONS = [
    { to: LIBRARY_HOME, label: 'Home', end: true },
    { to: gridHref('movies'), label: 'Movies', end: false },
    { to: gridHref('series'), label: 'Series', end: false },
] as const

/**
 * The strip across the top of every library screen: where in the library, a search, and a scan.
 *
 * The search box searches as it is typed into, and the address is the search: Back from a result
 * lands on the results, and a search page somebody was sent opens with its words in the box.
 */
export function LibraryBar() {
    const location = useLocation()
    const [params] = useSearchParams()
    const navigate = useNavigate()
    const onSearch = location.pathname === '/library/search'
    const asked = onSearch ? (params.get('q') ?? '') : ''
    const [query, setQuery] = useState(asked)
    const typed = useRef(false)

    // Back and Forward move the address under the box; the box follows, unless it is being typed in.
    useEffect(() => {
        if (!typed.current) setQuery(asked)
    }, [asked])

    useEffect(() => {
        if (!typed.current) return
        const timer = setTimeout(() => {
            typed.current = false
            void navigate(searchHref(query), { replace: onSearch })
        }, SEARCH_DEBOUNCE_MS)
        return () => {
            clearTimeout(timer)
        }
    }, [navigate, onSearch, query])

    return (
        <div className="flex flex-wrap items-center gap-2 px-2 pt-2">
            <nav aria-label="Library" className="flex min-h-finger items-center gap-1 md:min-h-0">
                {SECTIONS.map((section) => (
                    <NavLink
                        key={section.to}
                        to={section.to}
                        end={section.end}
                        className={({ isActive }) =>
                            cn(
                                'flex min-h-finger items-center rounded-md px-2.5 text-sm md:min-h-8',
                                isActive
                                    ? 'bg-primary font-medium text-primary-foreground'
                                    : 'text-muted-foreground hover:bg-accent',
                            )
                        }
                    >
                        {section.label}
                    </NavLink>
                ))}
            </nav>
            <label className="relative order-last flex w-full min-w-0 items-center sm:order-none sm:w-auto sm:flex-1">
                <Search
                    className="pointer-events-none absolute left-2.5 size-4 text-muted-foreground"
                    aria-hidden
                />
                <Input
                    type="search"
                    value={query}
                    onChange={(event) => {
                        typed.current = true
                        setQuery(event.target.value)
                    }}
                    aria-label="Search movies, series and episodes"
                    placeholder="Search movies, series, episodes"
                    className="min-h-finger pl-8 md:min-h-0"
                />
            </label>
            <ScanIndicator />
        </div>
    )
}

/**
 * A scan running on the server, said small. Nothing at all once it has finished.
 *
 * Asked once when a library screen opens, and then every couple of seconds only while the answer
 * is that a scan is running.
 */
function ScanIndicator() {
    const [scan, setScan] = useState<LibraryScanStatus | null>(null)

    useEffect(() => {
        let live = true
        let timer: number | undefined
        const look = async (): Promise<void> => {
            try {
                const status = await library.status()
                if (!live) return
                setScan(status.scan)
                if (status.scan.running) timer = window.setTimeout(() => void look(), SCAN_POLL_MS)
            } catch {
                // No indicator is the honest answer from a server that did not say.
            }
        }
        void look()
        return () => {
            live = false
            window.clearTimeout(timer)
        }
    }, [])

    const shown = scanIndicator(scan)
    if (shown === null) return null
    return (
        <div role="status" className="flex min-w-0 items-center gap-2 text-xs text-muted-foreground">
            <LoaderCircle className="size-3.5 shrink-0 animate-spin motion-reduce:animate-none" aria-hidden />
            <span className="truncate">{shown.label}</span>
            {shown.ratio > 0 && (
                <span className="hidden h-1 w-16 overflow-hidden rounded-sm bg-muted sm:block" aria-hidden>
                    <span
                        className="block h-full bg-primary"
                        style={{ width: `${String(Math.round(shown.ratio * 100))}%` }}
                    />
                </span>
            )}
        </div>
    )
}
