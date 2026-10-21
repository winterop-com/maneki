"""Source fingerprints: size + head/tail SHA-256, stable across renames and moves."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from maneki.video.library.fingerprint import CHUNK, fingerprint


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _fp(path: Path) -> str:
    return fingerprint(path, path.stat().st_size)


def test_small_file_hashes_whole_content(tmp_path: Path) -> None:
    data = os.urandom(CHUNK + 123)
    path = _write(tmp_path / "a.mkv", data)
    assert _fp(path) == f"{len(data)}:{hashlib.sha256(data).hexdigest()}"


def test_large_file_hashes_head_and_tail(tmp_path: Path) -> None:
    data = os.urandom(5 * CHUNK + 7)
    path = _write(tmp_path / "a.mkv", data)
    expected = hashlib.sha256(data[:CHUNK] + data[-CHUNK:]).hexdigest()
    assert _fp(path) == f"{len(data)}:{expected}"


def test_stable_across_rename_and_move(tmp_path: Path) -> None:
    data = os.urandom(3 * CHUNK)
    original = _write(tmp_path / "Movies" / "Heat (1995)" / "Heat.mkv", data)
    before = _fp(original)
    moved = tmp_path / "Other volume" / "heat.1995.1080p.mkv"
    moved.parent.mkdir()
    original.rename(moved)
    assert _fp(moved) == before


def test_changes_when_the_tail_changes(tmp_path: Path) -> None:
    data = bytearray(os.urandom(3 * CHUNK))
    path = _write(tmp_path / "a.mkv", bytes(data))
    before = _fp(path)
    data[-1] ^= 0xFF
    path.write_bytes(bytes(data))
    assert _fp(path) != before


def test_middle_bytes_are_not_read(tmp_path: Path) -> None:
    data = bytearray(os.urandom(3 * CHUNK))
    path = _write(tmp_path / "a.mkv", bytes(data))
    before = _fp(path)
    data[len(data) // 2] ^= 0xFF
    path.write_bytes(bytes(data))
    assert _fp(path) == before


def test_size_is_part_of_the_value(tmp_path: Path) -> None:
    a = _write(tmp_path / "a.mkv", b"\0" * (3 * CHUNK))
    b = _write(tmp_path / "b.mkv", b"\0" * (4 * CHUNK))
    assert _fp(a).split(":")[1] == _fp(b).split(":")[1]
    assert _fp(a) != _fp(b)


def test_missing_file_raises_oserror(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        fingerprint(tmp_path / "gone.mkv", 10)
