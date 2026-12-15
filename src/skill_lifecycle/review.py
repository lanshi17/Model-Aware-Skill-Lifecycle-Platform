"""Read-only content diffs between two stored asset revisions."""

from __future__ import annotations

import difflib
import hashlib
from dataclasses import dataclass
from enum import StrEnum

from skill_lifecycle.domain.revision import AssetKind
from skill_lifecycle.domain.types import SemVer, SkillName
from skill_lifecycle.ports import ContentStore


class ChangeKind(StrEnum):
    ADDED = "added"
    REMOVED = "removed"
    MODIFIED = "modified"


@dataclass(frozen=True)
class FileDiff:
    """One file-level change between two revisions."""

    path: str
    change: ChangeKind
    old_bytes: bytes | None
    new_bytes: bytes | None


def diff_versions(
    content_store: ContentStore,
    *,
    asset_kind: AssetKind,
    asset_name: SkillName,
    from_version: SemVer,
    to_version: SemVer,
) -> tuple[FileDiff, ...]:
    """Return changed, added, and removed files between two tagged versions."""
    old_ref = content_store.resolve_version(asset_kind, asset_name, from_version)
    new_ref = content_store.resolve_version(asset_kind, asset_name, to_version)
    old_files = content_store.read_revision(old_ref)
    new_files = content_store.read_revision(new_ref)
    diffs: list[FileDiff] = []
    for path in sorted(set(old_files) | set(new_files)):
        old_bytes = old_files.get(path)
        new_bytes = new_files.get(path)
        if old_bytes == new_bytes:
            continue
        if old_bytes is None:
            change = ChangeKind.ADDED
        elif new_bytes is None:
            change = ChangeKind.REMOVED
        else:
            change = ChangeKind.MODIFIED
        diffs.append(
            FileDiff(
                path=path,
                change=change,
                old_bytes=old_bytes,
                new_bytes=new_bytes,
            )
        )
    return tuple(diffs)


def render_diff(
    diff: FileDiff, *, from_label: str, to_label: str
) -> str:
    """Render one file change as a unified text diff or a binary summary."""
    old_text = _decode(diff.old_bytes)
    new_text = _decode(diff.new_bytes)
    if old_text is None or new_text is None:
        old_hash = _short_hash(diff.old_bytes)
        new_hash = _short_hash(diff.new_bytes)
        return (
            f"binary: {diff.path} {diff.change.value} "
            f"({old_hash} -> {new_hash})"
        )
    old_name = f"{from_label}:{diff.path}" if diff.old_bytes is not None else "/dev/null"
    new_name = f"{to_label}:{diff.path}" if diff.new_bytes is not None else "/dev/null"
    lines = list(
        difflib.unified_diff(
            old_text.splitlines(),
            new_text.splitlines(),
            fromfile=old_name,
            tofile=new_name,
            lineterm="",
        )
    )
    return "\n".join([f"{diff.change.value}: {diff.path}", *lines])


def _decode(value: bytes | None) -> str | None:
    if value is None:
        return ""
    if b"\x00" in value:
        return None
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _short_hash(value: bytes | None) -> str:
    if value is None:
        return "-"
    return hashlib.sha256(value).hexdigest()[:12]
