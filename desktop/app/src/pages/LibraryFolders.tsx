import { CircleCheck, FolderPlus, Trash2, Unplug } from 'lucide-react'
import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import { toast } from 'sonner'

import { useStandingDialog } from '@/components/library/Admin'
import { LibraryNotice } from '@/components/library/Marks'
import { Segmented } from '@/components/Segmented'
import { Skeleton } from '@/components/Skeleton'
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
import {
    FOLDER_TYPES,
    folderCounts,
    folderRemovalText,
    missingText,
    previewMissing,
    scannedLabel,
    type MissingPreview,
} from '@/lib/library-admin'
import { libraryScan, scanRequested } from '@/lib/library-scan'
import { isAdmin, sessionStore } from '@/lib/session'
import type { LibraryFolderType, LibraryFolderView } from '@/lib/types'

/** `/library/admin/folders`: the folders the library reads, for an admin. Nobody else is shown any. */
export function LibraryFoldersPage() {
    const admin = isAdmin(useStore(sessionStore))
    if (!admin) return <LibraryNotice>Only an admin can manage the library folders.</LibraryNotice>
    return <Folders />
}

/**
 * Every configured folder with its state and counts; add one, change what it holds, remove one,
 * and clear out what has gone missing.
 *
 * Every change is written to `maneki.toml` by the server, which then scans; the list is read again
 * when that scan ends, so the counts are the ones it found.
 */
function Folders() {
    // The folders, and when they were read: "scanned 5 min ago" is said against that moment.
    const [folders, setFolders] = useState<LibraryFolderView[] | null>(null)
    const [readAt, setReadAt] = useState(0)
    const [refusal, setRefusal] = useState<string | null>(null)
    const [removing, setRemoving] = useState<LibraryFolderView | null>(null)
    const [missing, setMissing] = useState<MissingPreview | null>(null)
    const [counting, setCounting] = useState(false)
    const live = useRef(true)

    const reload = useCallback(() => {
        library.folders().then(
            (found) => {
                if (!live.current) return
                setFolders(found)
                setReadAt(Date.now() / 1000)
                setRefusal(null)
            },
            (error: Error) => {
                if (live.current) setRefusal(error.message)
            },
        )
    }, [])

    useEffect(() => {
        live.current = true
        reload()
        return () => {
            live.current = false
        }
    }, [reload])

    // The end of a scan is new counts.
    const running = useStore(libraryScan)?.running === true
    const wasRunning = useRef(running)
    useEffect(() => {
        if (wasRunning.current && !running) reload()
        wasRunning.current = running
    }, [reload, running])

    const changed = useCallback(() => {
        scanRequested()
        reload()
    }, [reload])

    const setType = (folder: LibraryFolderView, type: LibraryFolderType): void => {
        if (folder.type === type) return
        library.setFolderType(folder.id, type).then(changed, (error: Error) => {
            toast.error(error.message)
        })
    }

    const countMissing = (): void => {
        setCounting(true)
        previewMissing().then(
            (preview) => {
                setCounting(false)
                setMissing(preview)
            },
            (error: Error) => {
                setCounting(false)
                toast.error(error.message)
            },
        )
    }

    return (
        <div className="flex flex-col gap-4 p-3">
            <div className="flex flex-wrap items-center gap-2">
                <h1 className="flex-1 text-base font-medium">Library folders</h1>
                <Button variant="outline" size="sm" disabled={counting} onClick={countMissing}>
                    <Trash2 aria-hidden />
                    Remove missing
                </Button>
            </div>
            <AddFolder onAdded={changed} />
            {refusal !== null && <LibraryNotice>{refusal}</LibraryNotice>}
            {refusal === null && folders === null && <Skeleton rows={3} />}
            {folders !== null && folders.length === 0 && (
                <p className="text-sm text-muted-foreground">No folders yet. Add one above.</p>
            )}
            {folders !== null && folders.length > 0 && (
                <ul aria-label="Folders" className="flex flex-col divide-y divide-border rounded-lg border">
                    {folders.map((folder) => (
                        <FolderRow
                            key={folder.id}
                            folder={folder}
                            nowS={readAt}
                            onType={(type) => setType(folder, type)}
                            onRemove={() => setRemoving(folder)}
                        />
                    ))}
                </ul>
            )}
            <RemoveFolderDialog
                folder={removing}
                onRemoved={() => {
                    setRemoving(null)
                    changed()
                }}
                onClose={() => setRemoving(null)}
            />
            <RemoveMissingDialog
                preview={missing}
                onRemoved={(removed) => {
                    setMissing(null)
                    toast.success(
                        `Removed ${String(removed.sources)} ${removed.sources === 1 ? 'source' : 'sources'} and ${String(removed.items)} ${removed.items === 1 ? 'item' : 'items'}.`,
                    )
                    reload()
                }}
                onClose={() => setMissing(null)}
            />
        </div>
    )
}

function FolderRow({
    folder,
    nowS,
    onType,
    onRemove,
}: {
    folder: LibraryFolderView
    nowS: number
    onType: (type: LibraryFolderType) => void
    onRemove: () => void
}) {
    return (
        <li className="flex flex-wrap items-center gap-x-3 gap-y-2 p-3">
            <div className="min-w-0 flex-1 basis-64">
                {/* The whole path: two folders on different disks often differ only at the end. */}
                <p className="font-mono text-sm break-all">{folder.path}</p>
                <p className="flex flex-wrap items-center gap-x-2 text-xs text-muted-foreground">
                    {folder.online ? (
                        <span className="inline-flex items-center gap-1">
                            <CircleCheck className="size-3.5 text-primary-ink" aria-hidden />
                            Online
                        </span>
                    ) : (
                        <span className="inline-flex items-center gap-1 text-foreground">
                            <Unplug className="size-3.5" aria-hidden />
                            Offline
                        </span>
                    )}
                    <span>{folderCounts(folder)}</span>
                    <span>{scannedLabel(folder.last_scan_at, nowS)}</span>
                </p>
            </div>
            <Segmented<LibraryFolderType>
                label={`What ${folder.path} holds`}
                value={folder.type}
                options={FOLDER_TYPES}
                onChoose={onType}
            />
            <Button variant="ghost" size="sm" aria-label={`Remove ${folder.path}`} onClick={onRemove}>
                <Trash2 aria-hidden />
                <span className="hidden sm:inline">Remove</span>
            </Button>
        </li>
    )
}

function AddFolder({ onAdded }: { onAdded: () => void }) {
    const [path, setPath] = useState('')
    const [type, setType] = useState<LibraryFolderType>('movies')
    const [busy, setBusy] = useState(false)
    const [refusal, setRefusal] = useState<string | null>(null)

    const submit = (event: FormEvent): void => {
        event.preventDefault()
        if (path.trim() === '') return
        setBusy(true)
        setRefusal(null)
        library.addFolder(path, type).then(
            () => {
                setBusy(false)
                setPath('')
                onAdded()
            },
            (error: Error) => {
                setBusy(false)
                setRefusal(error.message)
            },
        )
    }

    return (
        <AddFolderFields
            path={path}
            type={type}
            busy={busy}
            refusal={refusal}
            onPath={(next) => {
                setPath(next)
                setRefusal(null)
            }}
            onType={setType}
            onSubmit={submit}
        />
    )
}

/** The add form as drawn: the path, what it holds, and the server's refusal under the path. */
export function AddFolderFields({
    path,
    type,
    busy,
    refusal,
    onPath,
    onType,
    onSubmit,
}: {
    path: string
    type: LibraryFolderType
    busy: boolean
    refusal: string | null
    onPath: (path: string) => void
    onType: (type: LibraryFolderType) => void
    onSubmit: (event: FormEvent) => void
}) {
    return (
        <form onSubmit={onSubmit} aria-label="Add a folder" className="flex flex-col gap-1">
            <div className="flex flex-wrap items-center gap-2">
                <Input
                    value={path}
                    onChange={(event) => onPath(event.target.value)}
                    aria-label="Folder path"
                    aria-invalid={refusal !== null}
                    aria-describedby={refusal === null ? undefined : 'add-folder-refusal'}
                    placeholder="Folder on the server, e.g. /mnt/media/Movies"
                    className="min-w-0 flex-1 basis-64 font-mono"
                />
                <Segmented<LibraryFolderType>
                    label="What the new folder holds"
                    value={type}
                    options={FOLDER_TYPES}
                    onChoose={onType}
                />
                <Button type="submit" size="sm" disabled={busy || path.trim() === ''}>
                    <FolderPlus aria-hidden />
                    Add folder
                </Button>
            </div>
            {refusal !== null && (
                <p id="add-folder-refusal" role="alert" className="text-sm text-destructive">
                    {refusal}
                </p>
            )}
        </form>
    )
}

/** Yes to removing a folder, with what goes with it named. */
function RemoveFolderDialog({
    folder,
    onRemoved,
    onClose,
}: {
    folder: LibraryFolderView | null
    onRemoved: () => void
    onClose: () => void
}) {
    const [busy, setBusy] = useState(false)
    const [refusal, setRefusal] = useState<string | null>(null)
    // What the dialog says stays while it closes, rather than going blank under the animation.
    const [shown, setShown] = useState<LibraryFolderView | null>(folder)
    if (folder !== null && folder !== shown) setShown(folder)
    useStandingDialog(folder !== null)

    const confirm = (): void => {
        if (folder === null) return
        setBusy(true)
        setRefusal(null)
        library.removeFolder(folder.id).then(
            () => {
                setBusy(false)
                onRemoved()
            },
            (error: Error) => {
                setBusy(false)
                setRefusal(error.message)
            },
        )
    }

    return (
        <Dialog
            open={folder !== null}
            onOpenChange={(next) => {
                if (!next) {
                    setRefusal(null)
                    onClose()
                }
            }}
        >
            <DialogContent className="sm:max-w-md">
                <DialogHeader>
                    <DialogTitle>Remove this folder?</DialogTitle>
                    <DialogDescription className="font-mono break-all">{shown?.path}</DialogDescription>
                </DialogHeader>
                {shown !== null && <p className="text-sm">{folderRemovalText(shown)}</p>}
                {refusal !== null && <p className="text-sm text-destructive">{refusal}</p>}
                <DialogFooter>
                    <Button type="button" variant="outline" onClick={onClose}>
                        Cancel
                    </Button>
                    <Button type="button" variant="destructive" disabled={busy} onClick={confirm}>
                        Remove
                    </Button>
                </DialogFooter>
            </DialogContent>
        </Dialog>
    )
}

/** The dry run's counts, and the yes that removes them. Nothing to remove is said, not offered. */
function RemoveMissingDialog({
    preview,
    onRemoved,
    onClose,
}: {
    preview: MissingPreview | null
    onRemoved: (removed: { sources: number; items: number }) => void
    onClose: () => void
}) {
    const [busy, setBusy] = useState(false)
    const [refusal, setRefusal] = useState<string | null>(null)
    const [shown, setShown] = useState<MissingPreview | null>(preview)
    if (preview !== null && preview !== shown) setShown(preview)
    useStandingDialog(preview !== null)
    const text = shown === null ? null : missingText(shown.counts)

    const confirm = (): void => {
        if (preview === null) return
        setBusy(true)
        setRefusal(null)
        preview.confirm().then(
            (removed) => {
                setBusy(false)
                onRemoved(removed)
            },
            (error: Error) => {
                setBusy(false)
                setRefusal(error.message)
            },
        )
    }

    return (
        <Dialog
            open={preview !== null}
            onOpenChange={(next) => {
                if (!next) {
                    setRefusal(null)
                    onClose()
                }
            }}
        >
            <DialogContent className="sm:max-w-md">
                <DialogHeader>
                    <DialogTitle>{text === null ? 'Nothing is missing' : 'Remove missing?'}</DialogTitle>
                    <DialogDescription>
                        {text ?? 'Every source in the library is connected or on an offline folder.'}
                    </DialogDescription>
                </DialogHeader>
                {refusal !== null && <p className="text-sm text-destructive">{refusal}</p>}
                <DialogFooter>
                    <Button type="button" variant="outline" onClick={onClose}>
                        {text === null ? 'Close' : 'Cancel'}
                    </Button>
                    {text !== null && (
                        <Button type="button" variant="destructive" disabled={busy} onClick={confirm}>
                            Remove
                        </Button>
                    )}
                </DialogFooter>
            </DialogContent>
        </Dialog>
    )
}
