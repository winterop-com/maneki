import { Cat } from 'lucide-react'
import { useEffect } from 'react'
import { Navigate, Route, Routes } from 'react-router'

import { AppShell } from '@/components/AppShell'
import { useStore } from '@/hooks/use-store'
import { connect, sessionStore } from '@/lib/session'
import { setPlayerCredentials } from '@/lib/player'
import { BooksPage } from '@/pages/Books'
import {
    LibraryGridPage,
    LibraryHomePage,
    LibraryLayout,
    LibrarySearchPage,
    LibrarySeasonPage,
    LibrarySeriesPage,
} from '@/pages/Library'
import { LibraryFoldersPage } from '@/pages/LibraryFolders'
import { LibraryItemPage } from '@/pages/LibraryItem'
import { LibraryWatchPage } from '@/pages/LibraryWatch'
import { MusicPage } from '@/pages/Music'
import { NotFound } from '@/pages/NotFound'
import { PlaylistsPage } from '@/pages/Playlists'
import { RadioPage } from '@/pages/Radio'
import { SignIn } from '@/pages/SignIn'
import { VideoPage } from '@/pages/Video'
import { WatchPage } from '@/pages/Watch'
import { YouTubePage } from '@/pages/YouTube'

export default function App() {
    const session = useStore(sessionStore)

    useEffect(() => {
        void connect()
    }, [])

    // The player lives outside React and needs whatever the session holds.
    useEffect(() => {
        setPlayerCredentials(session.music)
    }, [session.music])

    // THE FIRST SECOND IS A SCREEN LIKE ANY OTHER. What `unknown` means is that the server has
    // not yet said what it has, which on a cold machine or a slow network is long enough to
    // read as an app that did not start. So it says whose it is and what it is doing -- the
    // mark, the name, and the one word that is true of it -- rather than painting a ground and
    // hoping the answer lands before anybody looks.
    if (session.phase === 'unknown') {
        return (
            // The same lockup the door wears, on the door's ground, so the first second and the
            // sign-in read as one thing rather than a small mark and then a large one.
            <div
                data-window-drag
                className="flex h-svh flex-col items-center justify-center gap-6 bg-terminal text-terminal-foreground"
            >
                <div className="flex items-center gap-5">
                    <span className="flex size-16 shrink-0 items-center justify-center rounded-2xl bg-terminal-accent text-terminal">
                        <Cat className="size-9" aria-hidden />
                    </span>
                    <span className="text-wordmark">maneki</span>
                </div>
                <p className="font-mono text-xs tracking-[0.18em] text-terminal-muted uppercase">
                    Connecting
                </p>
            </div>
        )
    }
    if (session.phase === 'signed-out') return <SignIn />
    // Listening without a server: radio is all there is, so it is all there is a route to.
    if (session.phase === 'radio') {
        return (
            <AppShell>
                <Routes>
                    <Route path="/radio" element={<RadioPage />} />
                    {/* Every other address belongs to a server: one left over from a session
                        (signed out on /music, then "Just listen to radio") goes to the radio. */}
                    <Route path="*" element={<Navigate to="/radio" replace />} />
                </Routes>
            </AppShell>
        )
    }

    return (
        <AppShell>
            <Routes>
                <Route path="/books" element={<BooksPage />} />
                <Route path="/books/:bookId" element={<BooksPage />} />
                <Route path="/library" element={<LibraryLayout />}>
                    <Route index element={<LibraryHomePage />} />
                    {/* Keyed so a switch between the two grids starts the other one fresh. */}
                    <Route path="movies" element={<LibraryGridPage key="movies" kind="movies" />} />
                    <Route path="series" element={<LibraryGridPage key="series" kind="series" />} />
                    <Route path="series/:seriesId" element={<LibrarySeriesPage />} />
                    <Route path="series/:seriesId/season/:seasonNo" element={<LibrarySeasonPage />} />
                    <Route path="item/:itemId" element={<LibraryItemPage />} />
                    <Route path="search" element={<LibrarySearchPage />} />
                    <Route path="admin/folders" element={<LibraryFoldersPage />} />
                </Route>
                <Route path="/library/watch/:itemId" element={<LibraryWatchPage />} />
                <Route path="/music" element={<MusicPage />} />
                <Route path="/music/artist/:artistId" element={<MusicPage />} />
                <Route path="/music/album/:albumId" element={<MusicPage />} />
                <Route path="/music/starred" element={<MusicPage view="starred" />} />
                <Route path="/playlists" element={<PlaylistsPage />} />
                <Route path="/playlists/:playlistId" element={<PlaylistsPage />} />
                <Route path="/radio" element={<RadioPage />} />
                <Route path="/video" element={<VideoPage />} />
                {/* The splat carries the whole of a folder's path, so a season is a link. */}
                <Route path="/video/browse/*" element={<VideoPage />} />
                <Route path="/video/v/:videoId" element={<WatchPage />} />
                <Route path="/youtube" element={<YouTubePage />} />
                <Route path="/youtube/c/:channelId" element={<YouTubePage />} />
                <Route path="/youtube/v/:videoId" element={<YouTubePage />} />
                <Route
                    path="/"
                    element={<Navigate to={session.capabilities?.audio ? '/music' : '/books'} replace />}
                />
                <Route
                    path="*"
                    element={<NotFound home={session.capabilities?.audio ? '/music' : '/books'} />}
                />
            </Routes>
        </AppShell>
    )
}
