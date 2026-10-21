"""Defensive readers for provider JSON: wrong types and blanks become empty values, never errors."""

from __future__ import annotations

from typing import Any


def as_dict(value: object) -> dict[str, Any]:
    """`value` when it is a JSON object, else an empty dict."""
    return value if isinstance(value, dict) else {}


def as_list(value: object) -> list[dict[str, Any]]:
    """The JSON objects in `value` when it is a list, else an empty list."""
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


def text(value: object) -> str | None:
    """A stripped non-empty string, else None."""
    if isinstance(value, str) and (stripped := value.strip()):
        return stripped
    return None


def as_int(value: object) -> int | None:
    """An int from an int or a decimal string (TVDB sends ids and years as strings), else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def as_float(value: object) -> float | None:
    """A float from a JSON number, else None."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def year_of(value: object) -> int | None:
    """The year of `YYYY` or an ISO date `YYYY-MM-DD`, else None."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value if value > 0 else None
    date = text(value)
    if date and len(date) >= 4 and date[:4].isdigit():
        return int(date[:4])
    return None
