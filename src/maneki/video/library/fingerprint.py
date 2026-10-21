"""Source fingerprints that survive renames and moves across volumes.

`"<size>:<sha256 of the first 1 MiB + the last 1 MiB>"`: two reads per
file whatever its size, so a cold scan of a USB or NAS library costs 2 MiB
per file, and the same bytes under any path or folder give the same value.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

CHUNK = 1024 * 1024


def fingerprint(path: Path, size: int) -> str:
    """Fingerprint of the media file at `path`, whose size is `size` bytes.

    Files up to 2 MiB are hashed whole; larger files hash their first and
    last MiB. Reads at most 2 MiB. Any `OSError` (missing file, unmounted
    volume, permission) propagates unchanged so the scanner can mark the
    source missing.
    """
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        if size <= 2 * CHUNK:
            digest.update(fh.read(size))
        else:
            digest.update(fh.read(CHUNK))
            fh.seek(size - CHUNK)
            digest.update(fh.read(CHUNK))
    return f"{size}:{digest.hexdigest()}"
