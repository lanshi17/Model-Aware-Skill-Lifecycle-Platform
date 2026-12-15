"""Agent skill-root discovery and release-gated symlink reconciliation."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, replace
from pathlib import Path

from skill_lifecycle.domain.errors import LifecycleError
from skill_lifecycle.storage.records import RecordStatus
from skill_lifecycle.storage.sqlite import SqliteMetadataRegistry

_AGENT_ROOTS_ENV = "SKILL_LIFECYCLE_AGENT_ROOTS"


class AgentLinkError(LifecycleError):
    """Agent skill roots could not be inspected or reconciled."""


@dataclass(frozen=True)
class AgentRootSpec:
    """One agent's skills directory managed through symlinks."""

    name: str
    path: Path


@dataclass(frozen=True)
class AgentRootReport:
    """Current or post-sync link state for one agent root."""

    name: str
    path: str
    exists: bool
    linked: tuple[str, ...]
    missing: tuple[str, ...]
    stale: tuple[str, ...]
    conflicts: tuple[str, ...]
    unmanaged: tuple[str, ...]
    created: tuple[str, ...] = ()
    replaced: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()


@dataclass(frozen=True)
class AgentSyncReport:
    """Planned or applied links across all configured agent roots."""

    skills_root: str
    database: str
    desired: tuple[str, ...]
    missing_sources: tuple[str, ...]
    dry_run: bool
    roots: tuple[AgentRootReport, ...]


def _candidate_roots() -> tuple[AgentRootSpec, ...]:
    home = Path.home()
    return (
        AgentRootSpec("claude", home / ".claude" / "skills"),
        AgentRootSpec("codex", home / ".codex" / "skills"),
        AgentRootSpec("opencode", home / ".config" / "opencode" / "skills"),
    )


def _parse_root_overrides(raw: str) -> tuple[AgentRootSpec, ...]:
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise AgentLinkError(f"{_AGENT_ROOTS_ENV} is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise AgentLinkError(f"{_AGENT_ROOTS_ENV} must be a JSON object")
    roots: list[AgentRootSpec] = []
    for name, value in sorted(parsed.items()):
        if not isinstance(name, str) or not name.strip():
            raise AgentLinkError(f"{_AGENT_ROOTS_ENV} contains a blank root name")
        if not isinstance(value, str) or not value.strip():
            raise AgentLinkError(
                f"{_AGENT_ROOTS_ENV} root {name!r} must be a non-empty path"
            )
        roots.append(AgentRootSpec(name.strip(), Path(value).expanduser()))
    if not roots:
        raise AgentLinkError(f"{_AGENT_ROOTS_ENV} must configure at least one root")
    return tuple(roots)


def configured_agent_roots() -> tuple[AgentRootSpec, ...]:
    """Return explicitly configured roots or installed built-in agent roots."""
    raw = os.environ.get(_AGENT_ROOTS_ENV)
    if raw is not None and raw.strip():
        return _parse_root_overrides(raw)
    return tuple(
        spec
        for spec in _candidate_roots()
        if spec.path.parent.exists() or spec.path.exists()
    )


def _released_targets(
    skills_root: Path,
    database: Path,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    if not database.exists():
        raise AgentLinkError(f"registry database {database} does not exist")
    with SqliteMetadataRegistry(database) as registry:
        records = registry.list_skills()
    desired: list[str] = []
    missing_sources: list[str] = []
    for record in sorted(records, key=lambda item: item.name):
        if record.status is not RecordStatus.ACTIVE:
            continue
        if record.release.current is None:
            continue
        if (skills_root / record.name / "SKILL.md").is_file():
            desired.append(record.name)
        else:
            missing_sources.append(record.name)
    return tuple(desired), tuple(missing_sources)


def _symlink_target(entry: Path) -> Path | None:
    try:
        raw = os.readlink(entry)
    except OSError:
        return None
    target = Path(raw)
    if not target.is_absolute():
        target = entry.parent / target
    return target.resolve(strict=False)


def _inside_central(target: Path, central: Path) -> bool:
    return target == central or target.is_relative_to(central)


def _scan_root(
    spec: AgentRootSpec,
    central: Path,
    desired: tuple[str, ...],
) -> AgentRootReport:
    desired_set = set(desired)
    if not spec.path.is_dir():
        return AgentRootReport(
            name=spec.name,
            path=str(spec.path),
            exists=False,
            linked=(),
            missing=tuple(desired),
            stale=(),
            conflicts=(),
            unmanaged=(),
        )
    entries = {entry.name: entry for entry in spec.path.iterdir()}
    linked: list[str] = []
    stale: list[str] = []
    conflicts: list[str] = []
    unmanaged: list[str] = []
    for name, entry in sorted(entries.items()):
        if entry.is_symlink():
            target = _symlink_target(entry)
            if target is None or not _inside_central(target, central):
                unmanaged.append(name)
                continue
            if name in desired_set and target == central / name:
                linked.append(name)
            else:
                stale.append(name)
            continue
        if name in desired_set:
            conflicts.append(name)
        else:
            unmanaged.append(name)
    missing = sorted(name for name in desired_set if name not in entries)
    return AgentRootReport(
        name=spec.name,
        path=str(spec.path),
        exists=True,
        linked=tuple(sorted(linked)),
        missing=tuple(missing),
        stale=tuple(sorted(stale)),
        conflicts=tuple(sorted(conflicts)),
        unmanaged=tuple(sorted(unmanaged)),
    )


def plan_agent_roots(
    *,
    skills_root: Path | str,
    database: Path | str,
    roots: tuple[AgentRootSpec, ...] | None = None,
) -> AgentSyncReport:
    """Inspect agent roots without modifying the filesystem."""
    central = Path(skills_root).expanduser().resolve()
    database_path = Path(database).expanduser()
    desired, missing_sources = _released_targets(central, database_path)
    selected = configured_agent_roots() if roots is None else roots
    reports = tuple(
        _scan_root(spec, central, desired) for spec in selected
    )
    return AgentSyncReport(
        skills_root=str(central),
        database=str(database_path),
        desired=desired,
        missing_sources=missing_sources,
        dry_run=True,
        roots=reports,
    )


def _create_link(root: Path, name: str, central: Path) -> str | None:
    link = root / name
    try:
        link.symlink_to(central / name, target_is_directory=True)
    except OSError as exc:
        return f"{link}: {exc}"
    return None


def _remove_link(link: Path) -> str | None:
    try:
        if link.is_symlink():
            link.unlink()
    except OSError as exc:
        return f"{link}: {exc}"
    return None


def _replace_link(root: Path, name: str, central: Path) -> str | None:
    error = _remove_link(root / name)
    if error is not None:
        return error
    return _create_link(root, name, central)


def _apply_missing_links(
    root: Path,
    missing: tuple[str, ...],
    central: Path,
) -> tuple[list[str], list[str]]:
    created: list[str] = []
    errors: list[str] = []
    for name in missing:
        error = _create_link(root, name, central)
        if error is None:
            created.append(name)
        else:
            errors.append(error)
    return created, errors


def _apply_stale_links(
    root: Path,
    desired: tuple[str, ...],
    stale: tuple[str, ...],
    central: Path,
) -> tuple[list[str], list[str], list[str]]:
    desired_set = set(desired)
    replaced: list[str] = []
    removed: list[str] = []
    errors: list[str] = []
    for name in stale:
        if name in desired_set:
            error = _replace_link(root, name, central)
            if error is not None:
                errors.append(error)
            else:
                replaced.append(name)
        else:
            error = _remove_link(root / name)
            if error is not None:
                errors.append(error)
            else:
                removed.append(name)
    return replaced, removed, errors


def _apply_root(
    spec: AgentRootSpec,
    central: Path,
    desired: tuple[str, ...],
    before: AgentRootReport,
    *,
    dry_run: bool,
) -> AgentRootReport:
    desired_set = set(desired)
    if dry_run:
        return replace(
            before,
            created=before.missing,
            replaced=tuple(name for name in before.stale if name in desired_set),
            removed=tuple(name for name in before.stale if name not in desired_set),
        )
    try:
        spec.path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return replace(before, errors=(f"{spec.path}: {exc}",))
    created, create_errors = _apply_missing_links(
        spec.path, before.missing, central
    )
    replaced, removed, stale_errors = _apply_stale_links(
        spec.path, desired, before.stale, central
    )
    after = _scan_root(spec, central, desired)
    return replace(
        after,
        created=tuple(created),
        replaced=tuple(replaced),
        removed=tuple(removed),
        errors=tuple(create_errors + stale_errors),
    )


def sync_agent_roots(
    *,
    skills_root: Path | str,
    database: Path | str,
    roots: tuple[AgentRootSpec, ...] | None = None,
    dry_run: bool = False,
) -> AgentSyncReport:
    """Reconcile managed agent symlinks with released skills in the registry."""
    central = Path(skills_root).expanduser().resolve()
    database_path = Path(database).expanduser()
    desired, missing_sources = _released_targets(central, database_path)
    selected = configured_agent_roots() if roots is None else roots
    reports: list[AgentRootReport] = []
    for spec in selected:
        before = _scan_root(spec, central, desired)
        reports.append(
            _apply_root(
                spec,
                central,
                desired,
                before,
                dry_run=dry_run,
            )
        )
    return AgentSyncReport(
        skills_root=str(central),
        database=str(database_path),
        desired=desired,
        missing_sources=missing_sources,
        dry_run=dry_run,
        roots=tuple(reports),
    )
