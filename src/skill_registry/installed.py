"""Default-managed installed skill pack under ``~/.agents/skills/``."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from skill_registry.domain.errors import LifecycleError
from skill_registry.domain.types import SemVer, validate_semver, version_key
from skill_registry.events import (
    EventKind,
    EventLedger,
    LifecycleEvent,
    create_event,
)
from skill_registry.ports import ContentStore, MetadataRegistry
from skill_registry.service import SkillService
from skill_registry.spec.bundle import parse_skill_bundle
from skill_registry.spec.filesystem import load_skill_directory
from skill_registry.storage.git import NothingToCommitError
from skill_registry.storage.records import SkillRecord


class InstalledSkillsError(LifecycleError):
    """The installed skills root or sync request is invalid."""


@dataclass(frozen=True)
class InstalledSkill:
    """One directory discovered directly under the managed skills root."""

    name: str
    path: Path
    content_hash: str
    valid: bool
    description: str | None
    files: Mapping[str, str | bytes]
    error: str | None = None


@dataclass(frozen=True)
class ImportOutcome:
    """Result of staging one installed-skill change as a pending candidate."""

    skill: str
    version: str
    status: str
    commit_sha: str


@dataclass(frozen=True)
class SyncResult:
    """Scan events and optional staged imports for one sync invocation."""

    skills_root: Path
    scanned: int
    valid: int
    invalid: int
    events: tuple[LifecycleEvent, ...]
    imported: tuple[ImportOutcome, ...] = ()
    errors: tuple[str, ...] = ()
    dry_run: bool = False


def content_hash(files: Mapping[str, str | bytes]) -> str:
    """Stable SHA-256 over sorted bundle paths and file bytes."""
    digest = hashlib.sha256()
    for path in sorted(files):
        data = files[path]
        payload = data.encode("utf-8") if isinstance(data, str) else data
        digest.update(path.encode("utf-8"))
        digest.update(b"\0")
        digest.update(payload)
        digest.update(b"\0")
    return digest.hexdigest()


def _is_installed_skill_directory(directory: Path) -> bool:
    if not directory.is_dir() or directory.name.startswith("."):
        return False
    return (directory / "SKILL.md").is_file()


def _read_failed_skill(directory: Path, exc: OSError) -> InstalledSkill:
    return InstalledSkill(
        name=directory.name,
        path=directory,
        content_hash=content_hash({}),
        valid=False,
        description=None,
        files={},
        error=f"could not read skill directory: {exc}",
    )


def _validated_skill(directory: Path, files: dict[str, str | bytes]) -> InstalledSkill:
    digest = content_hash(files)
    result = parse_skill_bundle(files, allow_extensions=True)
    if result.skill is None:
        return InstalledSkill(
            name=directory.name,
            path=directory,
            content_hash=digest,
            valid=False,
            description=None,
            files=files,
            error=result.report.format(),
        )
    return InstalledSkill(
        name=directory.name,
        path=directory,
        content_hash=digest,
        valid=True,
        description=result.skill.document.frontmatter.description,
        files=files,
    )


def _scan_installed_skill(directory: Path) -> InstalledSkill:
    try:
        files = load_skill_directory(directory)
    except OSError as exc:
        return _read_failed_skill(directory, exc)
    return _validated_skill(directory, files)


def inspect_skill_directory(directory: Path) -> InstalledSkill:
    """Read and validate one skill directory without scanning a root."""
    return _scan_installed_skill(directory)


def scan_installed(root: Path | str) -> tuple[InstalledSkill, ...]:
    """Scan non-hidden child directories containing ``SKILL.md``."""
    path = Path(root).expanduser()
    if not path.is_dir():
        raise InstalledSkillsError(f"skills root {path} does not exist")
    return tuple(
        _scan_installed_skill(directory)
        for directory in sorted(path.iterdir())
        if _is_installed_skill_directory(directory)
    )


_PREVIOUS_STATE_EVENTS = frozenset(
    {
        EventKind.SKILL_ADDED,
        EventKind.SKILL_CHANGED,
        EventKind.SKILL_INVALID,
    }
)


def _event_state(event: LifecycleEvent) -> tuple[str, str] | None:
    if event.event not in _PREVIOUS_STATE_EVENTS:
        return None
    content_hash_value = event.data.get("content_hash")
    status = event.data.get("status")
    if isinstance(content_hash_value, str) and isinstance(status, str):
        return content_hash_value, status
    return None


def _apply_previous_event_state(
    states: dict[str, tuple[str, str]],
    event: LifecycleEvent,
) -> None:
    skill = event.skill
    if skill is None:
        return
    if event.event is EventKind.SKILL_REMOVED:
        states.pop(skill, None)
        return
    state = _event_state(event)
    if state is not None:
        states[skill] = state


def _previous_states(
    events: tuple[LifecycleEvent, ...],
) -> dict[str, tuple[str, str]]:
    states: dict[str, tuple[str, str]] = {}
    for event in events:
        _apply_previous_event_state(states, event)
    return states


def _event_data(skill: InstalledSkill, *, previous_hash: str | None = None) -> dict[str, object]:
    data: dict[str, object] = {
        "content_hash": skill.content_hash,
        "status": "valid" if skill.valid else "invalid",
        "path": str(skill.path),
    }
    if skill.description is not None:
        data["description"] = skill.description
    if skill.error is not None:
        data["error"] = skill.error
    if previous_hash is not None:
        data["previous_hash"] = previous_hash
    return data


def _version_parts(version: str) -> tuple[int, int, int]:
    core = version.split("+", 1)[0].split("-", 1)[0]
    major, minor, patch = (int(part) for part in core.split("."))
    return major, minor, patch


def _bumped_version(parts: tuple[int, int, int], bump: str) -> SemVer:
    major, minor, patch = parts
    if bump == "major":
        return f"{major + 1}.0.0"
    if bump == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def _validated_bump(bump: str) -> str:
    if bump not in {"major", "minor", "patch"}:
        raise InstalledSkillsError(f"unknown version bump {bump!r}")
    return bump


def _record_versions(record: SkillRecord) -> list[SemVer]:
    return [item.version for item in record.release.history] + [
        item.version for item in record.candidates
    ]


def next_version(
    record: SkillRecord | None, *, initial: SemVer, bump: str
) -> SemVer:
    """Pick the first free version above released and pending versions."""
    checked_bump = _validated_bump(bump)
    if record is None:
        return initial
    versions = _record_versions(record)
    if not versions:
        return initial
    latest = max(versions, key=version_key)
    return _bumped_version(_version_parts(latest), checked_bump)


def _skill_status(skill: InstalledSkill) -> str:
    return "valid" if skill.valid else "invalid"


def _new_skill_event_kind(valid: bool) -> EventKind:
    return EventKind.SKILL_ADDED if valid else EventKind.SKILL_INVALID


def _changed_skill_event_kind(valid: bool) -> EventKind:
    return EventKind.SKILL_CHANGED if valid else EventKind.SKILL_INVALID


def _change_kind(
    skill: InstalledSkill, prior: tuple[str, str] | None
) -> EventKind | None:
    status = _skill_status(skill)
    if prior is None:
        return _new_skill_event_kind(skill.valid)
    if prior == (skill.content_hash, status):
        return None
    return _changed_skill_event_kind(skill.valid)


def _skill_change_event(
    skill: InstalledSkill,
    kind: EventKind,
    prior: tuple[str, str] | None,
) -> LifecycleEvent:
    return create_event(
        kind,
        skill=skill.name,
        source="installed-sync",
        detail=f"{kind.value} {skill.name}",
        data=_event_data(
            skill, previous_hash=None if prior is None else prior[0]
        ),
    )


def _detect_changes(
    skills: tuple[InstalledSkill, ...],
    previous: Mapping[str, tuple[str, str]],
) -> tuple[list[LifecycleEvent], list[InstalledSkill]]:
    events: list[LifecycleEvent] = []
    changed_valid: list[InstalledSkill] = []
    for skill in skills:
        prior = previous.get(skill.name)
        kind = _change_kind(skill, prior)
        if kind is None:
            continue
        if skill.valid:
            changed_valid.append(skill)
        events.append(_skill_change_event(skill, kind, prior))
    return events, changed_valid


def _removed_events(
    previous: Mapping[str, tuple[str, str]],
    current_names: set[str],
) -> list[LifecycleEvent]:
    return [
        create_event(
            EventKind.SKILL_REMOVED,
            skill=name,
            source="installed-sync",
            detail=f"removed {name}",
            data={
                "content_hash": previous[name][0],
                "previous_status": previous[name][1],
                "status": "removed",
            },
        )
        for name in sorted(set(previous) - current_names)
    ]


def _stage_changes(
    service: SkillService,
    registry: MetadataRegistry,
    changed_valid: list[InstalledSkill],
    *,
    bump: str,
    initial_version: SemVer,
) -> tuple[list[ImportOutcome], list[str], list[LifecycleEvent]]:
    imported: list[ImportOutcome] = []
    errors: list[str] = []
    events: list[LifecycleEvent] = []
    for skill in changed_valid:
        existing = registry.get_skill(skill.name)
        version = next_version(existing, initial=initial_version, bump=bump)
        try:
            result = service.import_skill(
                dict(skill.files),
                version=version,
                message=(
                    f"sync installed skill {skill.name} "
                    f"({skill.content_hash[:12]})"
                ),
                proposed_by="installed-sync",
                allow_extensions=True,
            )
        except NothingToCommitError:
            # The installed content matches the already-released bundle; the
            # ledger change event is still enough to converge previous state.
            continue
        except LifecycleError as exc:
            errors.append(f"{skill.name}: {exc}")
            events.append(
                create_event(
                    EventKind.SKILL_IMPORT_FAILED,
                    skill=skill.name,
                    source="installed-sync",
                    detail=str(exc),
                    data={
                        "version": version,
                        "content_hash": skill.content_hash,
                        "error": str(exc),
                    },
                )
            )
            continue
        imported.append(
            ImportOutcome(
                skill=skill.name,
                version=version,
                status=result.status,
                commit_sha=result.content_ref.commit_sha,
            )
        )
        events.append(
            create_event(
                EventKind.SKILL_IMPORTED,
                skill=skill.name,
                source="installed-sync",
                detail=f"staged {skill.name}@{version} from installed skills",
                data={
                    "version": version,
                    "status": result.status,
                    "commit_sha": result.content_ref.commit_sha,
                    "content_hash": skill.content_hash,
                    "asset_kind": "skill",
                },
            )
        )
    return imported, errors, events


def _validate_sync_options(initial_version: SemVer, bump: str) -> None:
    try:
        validate_semver(initial_version)
    except ValueError as exc:
        raise InstalledSkillsError(str(exc)) from exc
    if bump not in {"major", "minor", "patch"}:
        raise InstalledSkillsError(f"unknown version bump {bump!r}")


def _apply_sync_changes(
    content_store: ContentStore | None,
    registry: MetadataRegistry | None,
    changed_valid: list[InstalledSkill],
    *,
    bump: str,
    initial_version: SemVer,
) -> tuple[list[ImportOutcome], list[str], list[LifecycleEvent]]:
    if content_store is None or registry is None:
        raise InstalledSkillsError(
            "apply requires a content store and metadata registry"
        )
    return _stage_changes(
        SkillService(content_store, registry),
        registry,
        changed_valid,
        bump=bump,
        initial_version=initial_version,
    )


def _append_sync_events(
    ledger: EventLedger | None,
    events: list[LifecycleEvent],
    *,
    dry_run: bool,
) -> None:
    if ledger is None or dry_run:
        return
    for event in events:
        ledger.append(event)


def _ledger_events(
    ledger: EventLedger | None,
) -> tuple[LifecycleEvent, ...]:
    if ledger is None:
        return ()
    return ledger.read()


def _collect_sync_changes(
    skills: tuple[InstalledSkill, ...],
    previous: Mapping[str, tuple[str, str]],
) -> tuple[list[LifecycleEvent], list[InstalledSkill]]:
    current = {skill.name: skill for skill in skills}
    events, changed_valid = _detect_changes(skills, previous)
    events.extend(_removed_events(previous, set(current)))
    return events, changed_valid


def _sync_import_batch(
    *,
    apply: bool,
    dry_run: bool,
    content_store: ContentStore | None,
    registry: MetadataRegistry | None,
    changed_valid: list[InstalledSkill],
    bump: str,
    initial_version: SemVer,
) -> tuple[list[ImportOutcome], list[str], list[LifecycleEvent]]:
    if not (apply and not dry_run):
        return [], [], []
    imported, errors, import_events = _apply_sync_changes(
        content_store,
        registry,
        changed_valid,
        bump=bump,
        initial_version=initial_version,
    )
    return imported, errors, import_events


def _skill_validity_counts(
    skills: tuple[InstalledSkill, ...],
) -> tuple[int, int]:
    valid = sum(1 for skill in skills if skill.valid)
    return valid, len(skills) - valid


def sync_installed(
    root: Path | str,
    ledger: EventLedger | None,
    *,
    dry_run: bool = False,
    apply: bool = False,
    content_store: ContentStore | None = None,
    registry: MetadataRegistry | None = None,
    bump: str = "patch",
    initial_version: SemVer = "0.1.0",
) -> SyncResult:
    """Emit add/change/remove/invalid events and optionally stage candidates."""
    _validate_sync_options(initial_version, bump)
    path = Path(root).expanduser()
    previous = _previous_states(_ledger_events(ledger))
    skills = scan_installed(path)
    events, changed_valid = _collect_sync_changes(skills, previous)
    imported, errors, import_events = _sync_import_batch(
        apply=apply,
        dry_run=dry_run,
        content_store=content_store,
        registry=registry,
        changed_valid=changed_valid,
        bump=bump,
        initial_version=initial_version,
    )
    events.extend(import_events)
    _append_sync_events(ledger, events, dry_run=dry_run)
    valid, invalid = _skill_validity_counts(skills)
    return SyncResult(
        skills_root=path,
        scanned=len(skills),
        valid=valid,
        invalid=invalid,
        events=tuple(events),
        imported=tuple(imported),
        errors=tuple(errors),
        dry_run=dry_run,
    )
