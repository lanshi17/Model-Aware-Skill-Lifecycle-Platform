"""Bounded UTF-8 reads for external skill files crossing the interop boundary."""

from __future__ import annotations

from pathlib import Path

from skill_registry.domain.errors import LifecycleError

MAX_SKILL_FILE_BYTES = 256 * 1024


class FileBoundaryError(LifecycleError):
    """A file crossing the interop boundary is unreadable, binary, or too large."""


def read_utf8_bounded(
    path: Path,
    *,
    label: str,
    max_bytes: int = MAX_SKILL_FILE_BYTES,
) -> str:
    """Read one UTF-8 text file with a hard byte cap."""
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise FileBoundaryError(f"could not read {label}: {exc}") from exc
    if size > max_bytes:
        raise FileBoundaryError(f"{label} exceeds {max_bytes} bytes")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise FileBoundaryError(f"could not read {label}: {exc}") from exc
    if len(raw) > max_bytes:
        raise FileBoundaryError(f"{label} exceeds {max_bytes} bytes")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FileBoundaryError(f"{label} is not UTF-8 text") from exc
