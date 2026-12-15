"""Discover skills across the central library and configured agent roots."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from skill_lifecycle.agents import (
    AgentRootSpec,
    configured_agent_roots,
    inside_central,
    symlink_target,
)
from skill_lifecycle.domain.errors import LifecycleError
from skill_lifecycle.installed import (
    InstalledSkill,
    inspect_skill_directory,
    scan_installed,
)
from skill_lifecycle.storage.records import RecordStatus, SkillRecord
from skill_lifecycle.storage.sqlite import SqliteMetadataRegistry


class DiscoveryError(LifecycleError):
    """Skill discovery could not inspect the requested roots."""


@dataclass(frozen=True)
class DiscoveredSkill:
    """One skill occurrence found in the central library or an agent root."""

    name: str
    path: str
    location: str
    kind: str
    valid: bool
    management: str
    released_version: str | None = None
    pending_versions: tuple[str, ...] = ()
    description: str | None = None
    content_hash: str | None = None
    target: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class DiscoveryReport:
    """All discovered skills with duplicate unmanaged-source detection."""

    skills_root: str
    database: str | None
    roots: tuple[str, ...]
    skills: tuple[DiscoveredSkill, ...]
    duplicate_names: tuple[str, ...]
    counts: dict[str, int]


def _registry_records(
    database: Path | str | None,
) -> tuple[dict[str, SkillRecord], str | None]:
    if database is None:
        return {}, None
    path = Path(database).expanduser()
    if not path.exists():
        return {}, None
    with SqliteMetadataRegistry(path) as registry:
        records = registry.list_skills()
    return {record.name: record for record in records}, str(path)


def _management(
    record: SkillRecord | None,
) -> tuple[str, str | None, tuple[str, ...]]:
    if record is None:
        return "unregistered", None, ()
    pending = tuple(candidate.version for candidate in record.candidates)
    current = record.release.current
    current_version = current.version if current is not None else None
    if record.status is RecordStatus.RETIRED:
        return "retired", current_version, pending
    if current is not None:
        return "released", current_version, pending
    if pending:
        return "pending", None, pending
    return "unreleased", None, pending


def _discovered_from_info(
    info: InstalledSkill,
    *,
    location: str,
    kind: str,
    path: Path,
    records: dict[str, SkillRecord],
    target: Path | None = None,
) -> DiscoveredSkill:
    management, released, pending = _management(records.get(info.name))
    return DiscoveredSkill(
        name=info.name,
        path=str(path),
        location=location,
        kind=kind,
        valid=info.valid,
        management=management,
        released_version=released,
        pending_versions=pending,
        description=info.description,
        content_hash=info.content_hash if info.valid else None,
        target=None if target is None else str(target),
        error=info.error,
    )


def _broken_link(
    name: str,
    path: Path,
    target: Path,
    location: str,
    records: dict[str, SkillRecord],
) -> DiscoveredSkill:
    management, released, pending = _management(records.get(name))
    return DiscoveredSkill(
        name=name,
        path=str(path),
        location=location,
        kind="broken_link",
        valid=False,
        management=management,
        released_version=released,
        pending_versions=pending,
        target=str(target),
        error="symbolic link target is not a valid skill directory",
    )


def _inspect_agent_symlink(
    entry: Path,
    *,
    central: Path,
    location: str,
    records: dict[str, SkillRecord],
) -> DiscoveredSkill | None:
    target = symlink_target(entry)
    if target is None:
        return None
    inside = inside_central(target, central)
    if target.is_dir() and (target / "SKILL.md").is_file():
        info = inspect_skill_directory(target)
        kind = "linked" if inside else "external"
        return _discovered_from_info(
            info,
            location=location,
            kind=kind,
            path=entry,
            records=records,
            target=target,
        )
    if inside and target.exists():
        return None
    return _broken_link(entry.name, entry, target, location, records)


def _inspect_agent_entry(
    entry: Path,
    *,
    central: Path,
    location: str,
    records: dict[str, SkillRecord],
) -> DiscoveredSkill | None:
    if entry.name.startswith("."):
        return None
    if entry.is_symlink():
        return _inspect_agent_symlink(
            entry,
            central=central,
            location=location,
            records=records,
        )
    if not entry.is_dir() or not (entry / "SKILL.md").is_file():
        return None
    info = inspect_skill_directory(entry)
    return _discovered_from_info(
        info,
        location=location,
        kind="unmanaged",
        path=entry,
        records=records,
    )


def _discover_agent_root(
    spec: AgentRootSpec,
    central: Path,
    records: dict[str, SkillRecord],
) -> list[DiscoveredSkill]:
    if not spec.path.is_dir():
        return []
    found: list[DiscoveredSkill] = []
    for entry in sorted(spec.path.iterdir()):
        discovered = _inspect_agent_entry(
            entry,
            central=central,
            location=spec.name,
            records=records,
        )
        if discovered is not None:
            found.append(discovered)
    return found


def _duplicate_names(skills: list[DiscoveredSkill]) -> tuple[str, ...]:
    paths: dict[str, set[str]] = defaultdict(set)
    for skill in skills:
        if skill.kind == "linked":
            continue
        paths[skill.name].add(skill.path)
    return tuple(
        sorted(name for name, locations in paths.items() if len(locations) > 1)
    )


def _counts(skills: list[DiscoveredSkill]) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for skill in skills:
        counts[skill.kind] += 1
    return dict(sorted(counts.items()))


def discover_skills(
    *,
    skills_root: Path | str,
    database: Path | str | None = None,
    roots: tuple[AgentRootSpec, ...] | None = None,
) -> DiscoveryReport:
    """Scan the central library and agent roots for skill directories."""
    central = Path(skills_root).expanduser().resolve()
    if not central.is_dir():
        raise DiscoveryError(f"skills root {central} does not exist")
    records, database_str = _registry_records(database)
    found: list[DiscoveredSkill] = []
    for info in scan_installed(central):
        found.append(
            _discovered_from_info(
                info,
                location="central",
                kind="managed",
                path=info.path,
                records=records,
            )
        )
    selected = configured_agent_roots() if roots is None else roots
    for spec in selected:
        found.extend(_discover_agent_root(spec, central, records))
    return DiscoveryReport(
        skills_root=str(central),
        database=database_str,
        roots=tuple(spec.name for spec in selected),
        skills=tuple(found),
        duplicate_names=_duplicate_names(found),
        counts=_counts(found),
    )
