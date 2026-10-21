import { FolderCog, LoaderCircle, RefreshCw, Search } from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'
import { Link, NavLink, useLocation, useNavigate, useSearchParams } from 'react-router'
import { toast } from 'sonner'

import { buttonVariants, Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useStore } from '@/hooks/use-store'
import { LIBRARY_FOLDERS, LIBRARY_HOME, gridHref, scanIndicator, searchHref } from '@/lib/library'
import { libraryScan, rescan, watchScan } from '@/lib/library-scan'
import { isAdmin, sessionStore } from '@/lib/session'
import { cn } from '@/lib/utils'

export const RESCAN_LABEL = 'Rescan the library'
export const FOLDERS_LABEL = 'Library folders'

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
 *
 * An admin also gets Rescan and the way to the folders screen; nobody else is offered either.
 */
export function LibraryBar() {
    const admin = isAdmin(useStore(sessionStore))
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
            {admin && <AdminControls />}
        </div>
    )
}

/** Rescan, and the folders screen. Only drawn for an admin. */
function AdminControls() {
    const scan = useStore(libraryScan)
    const running = scan?.running === true
    const start = useCallback(() => {
        rescan().catch((error: Error) => {
            toast.error(error.message)
        })
    }, [])
    return (
        <div className="flex items-center gap-1">
            <Button
                variant="outline"
                size="sm"
                aria-label={RESCAN_LABEL}
                title={running ? 'A scan is already running' : RESCAN_LABEL}
                disabled={running}
                onClick={start}
            >
                <RefreshCw className="size-4" aria-hidden />
            </Button>
            <Link
                to={LIBRARY_FOLDERS}
                aria-label={FOLDERS_LABEL}
                title={FOLDERS_LABEL}
                className={cn(
                    buttonVariants({ variant: 'outline', size: 'sm' }),
                    'control-link min-w-finger md:min-w-0',
                )}
            >
                <FolderCog className="size-4" aria-hidden />
            </Link>
        </div>
    )
}

/**
 * A scan running on the server, said small. Nothing at all once it has finished.
 *
 * Asked once when a library screen opens, and then every couple of seconds only while the answer
 * is that a scan is running; see `lib/library-scan`.
 */
function ScanIndicator() {
    const scan = useStore(libraryScan)
    useEffect(() => watchScan(), [])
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
