"""Local-first lifecycle event ledger and installed-skill read hook."""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, field_validator

from skill_registry.domain.errors import LifecycleError

_OFF_VALUES = frozenset({"0", "off", "false", "none"})


class EventLedgerError(LifecycleError):
    """The lifecycle event ledger or hook could not be accessed."""


class EventKind(StrEnum):
    """Stable names for append-only lifecycle events."""

    SKILL_READ = "skill.read"
    SKILL_SEARCH = "skill.search"
    SKILL_ADDED = "skill.added"
    SKILL_CHANGED = "skill.changed"
    SKILL_REMOVED = "skill.removed"
    SKILL_INVALID = "skill.invalid"
    SKILL_IMPORTED = "skill.imported"
    SKILL_IMPORT_FAILED = "skill.import_failed"
    WORKFLOW_IMPORTED = "workflow.imported"
    PROMPT_IMPORTED = "prompt.imported"
    CANDIDATE_PROMOTED = "candidate.promoted"
    CANDIDATE_REJECTED = "candidate.rejected"
    RELEASE_ROLLED_BACK = "release.rolled_back"
    SKILL_RETIRED = "skill.retired"
    OPTIMIZER_PROPOSED = "optimizer.proposed"
    EVALUATION_COMPLETED = "evaluation.completed"
    MERGE_COMPLETED = "merge.completed"
    SPLIT_COMPLETED = "split.completed"


def default_skills_root() -> Path:
    """Default managed skill pack: env override or ``~/.agents/skills/``."""
    override = os.environ.get("SKILL_REGISTRY_SKILLS_ROOT")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".agents" / "skills"


def resolve_event_log(
    event_log: Path | None = None, *, skills_root: Path | None = None
) -> Path | None:
    """Resolve the ledger path; env override wins over the skills root default."""
    if event_log is not None:
        return event_log.expanduser()
    override = os.environ.get("SKILL_REGISTRY_EVENTS")
    if override:
        if override.strip().lower() in _OFF_VALUES:
            return None
        return Path(override).expanduser()
    root = skills_root if skills_root is not None else default_skills_root()
    return root.expanduser() / ".skill-registry.jsonl"


def device_id() -> str:
    """Stable local device id, matching skill-usage's environment convention."""
    raw = os.environ.get("SKILL_REGISTRY_DEVICE") or socket.gethostname() or "unknown"
    return re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-")[:48] or "unknown"


def resolve_shared_ledger(
    shared_ledger: Path | str | None = None,
    *,
    skills_root: Path | str | None = None,
) -> Path | None:
    """Resolve the shared ledger directory; explicit arg wins over env/config."""
    if shared_ledger is not None:
        return Path(shared_ledger).expanduser()
    override = os.environ.get("SKILL_REGISTRY_SHARED_LEDGER")
    if override:
        if override.strip().lower() in _OFF_VALUES:
            return None
        return Path(override).expanduser()
    root = (
        default_skills_root()
        if skills_root is None
        else Path(skills_root).expanduser()
    )
    candidate = root / ".skill-registry-shared"
    return candidate if candidate.is_dir() else None


def shared_ledger_shard(
    shared_ledger: Path | str,
    *,
    device: str | None = None,
) -> Path:
    """Return the append target for one device under the shared ledger."""
    name = device if device is not None else device_id()
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-")[:48] or "unknown"
    return Path(shared_ledger).expanduser() / f"{safe}.jsonl"


def shared_ledger_paths(shared_ledger: Path | str) -> tuple[Path, ...]:
    """Return existing per-device JSONL shards in a shared ledger directory."""
    directory = Path(shared_ledger).expanduser()
    if not directory.exists():
        return ()
    if not directory.is_dir():
        raise EventLedgerError(f"shared ledger {directory} is not a directory")
    return tuple(
        sorted(path for path in directory.glob("*.jsonl") if path.is_file())
    )


def _duration_delta(match: re.Match[str]) -> timedelta:
    amount = int(match.group(1))
    unit = match.group(2)
    if unit == "d":
        return timedelta(days=amount)
    if unit == "h":
        return timedelta(hours=amount)
    return timedelta(minutes=amount)


def _parse_iso_since(value: str, original: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise EventLedgerError(f"invalid --since value {original!r}") from exc
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def parse_since(text: str | None) -> datetime | None:
    """Parse ``30d``/``12h``/``5m`` durations or an ISO timestamp."""
    if text is None:
        return None
    value = text.strip()
    match = re.fullmatch(r"(\d+)([dhm])", value)
    if match is not None:
        return datetime.now(UTC) - _duration_delta(match)
    return _parse_iso_since(value, text)


def _check_json_mapping(value: Mapping[str, Any]) -> Mapping[str, Any]:
    try:
        json.dumps(value, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"event data must be JSON-serializable: {exc}") from exc
    return value


class LifecycleEvent(BaseModel):
    """One append-only lifecycle event line."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ts: AwareDatetime
    event: EventKind
    skill: str | None = None
    source: str = Field(default="lifecycle", min_length=1)
    device: str = Field(min_length=1)
    cwd: str | None = None
    detail: str = ""
    data: Mapping[str, Any] = Field(default_factory=dict)

    @field_validator("skill")
    @classmethod
    def _skill_not_blank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("skill must not be blank when present")
        return value

    @field_validator("data")
    @classmethod
    def _data_is_json(cls, value: Mapping[str, Any]) -> Mapping[str, Any]:
        return _check_json_mapping(value)


def create_event(
    event: EventKind,
    *,
    skill: str | None = None,
    source: str = "lifecycle",
    detail: str = "",
    data: Mapping[str, Any] | None = None,
    device: str | None = None,
    cwd: str | None = None,
    ts: datetime | None = None,
) -> LifecycleEvent:
    return LifecycleEvent(
        ts=ts or datetime.now(UTC),
        event=event,
        skill=skill,
        source=source,
        device=device or device_id(),
        cwd=os.getcwd() if cwd is None else cwd,
        detail=detail,
        data={} if data is None else data,
    )


class EventLedger:
    """Append-only JSONL ledger with lenient reads of malformed lines."""

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path).expanduser()

    @property
    def path(self) -> Path:
        return self._path

    def append(self, event: LifecycleEvent) -> None:
        try:
            line = json.dumps(
                event.model_dump(mode="json"),
                sort_keys=True,
                ensure_ascii=False,
            )
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(line + "\n")
        except OSError as exc:
            raise EventLedgerError(
                f"could not write event ledger {self._path}: {exc}"
            ) from exc

    def append_event(
        self,
        event: EventKind,
        *,
        skill: str | None = None,
        source: str = "lifecycle",
        detail: str = "",
        data: Mapping[str, Any] | None = None,
        device: str | None = None,
        cwd: str | None = None,
        ts: datetime | None = None,
    ) -> LifecycleEvent:
        created = create_event(
            event,
            skill=skill,
            source=source,
            detail=detail,
            data=data,
            device=device,
            cwd=cwd,
            ts=ts,
        )
        self.append(created)
        return created

    def read(
        self,
        *,
        skill: str | None = None,
        event: EventKind | None = None,
        since: datetime | None = None,
    ) -> tuple[LifecycleEvent, ...]:
        text = _read_ledger_text(self._path)
        if text is None:
            return ()
        events: list[LifecycleEvent] = []
        for raw_line in text.splitlines():
            parsed = _parse_event_line(raw_line)
            if parsed is None or not _event_matches(
                parsed, skill=skill, event=event, since=since
            ):
                continue
            events.append(parsed)
        return tuple(events)


def read_ledger_events(
    event_log: Path | str | None,
    shared_ledger: Path | str | None = None,
    *,
    skills_root: Path | str | None = None,
    skill: str | None = None,
    event: EventKind | None = None,
    since: datetime | None = None,
) -> tuple[LifecycleEvent, ...]:
    """Read local and shared ledgers, deduplicating repeated events."""
    local_events: tuple[LifecycleEvent, ...] = ()
    if event_log is not None:
        local_events = EventLedger(event_log).read(
            skill=skill, event=event, since=since
        )
    directory = resolve_shared_ledger(shared_ledger, skills_root=skills_root)
    if directory is None:
        return local_events
    shared_events: list[LifecycleEvent] = []
    for path in shared_ledger_paths(directory):
        shared_events.extend(
            EventLedger(path).read(skill=skill, event=event, since=since)
        )
    if not shared_events:
        return local_events
    merged = dedupe_events([*local_events, *shared_events])
    return tuple(sorted(merged, key=lambda item: item.ts))


def append_shared_event(
    event: LifecycleEvent,
    shared_ledger: Path | str | None = None,
    *,
    skills_root: Path | str | None = None,
) -> Path | None:
    """Append one event to this device's shard when a shared ledger is set."""
    directory = resolve_shared_ledger(shared_ledger, skills_root=skills_root)
    if directory is None:
        return None
    shard = shared_ledger_shard(directory)
    EventLedger(shard).append(event)
    return shard


def _read_ledger_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise EventLedgerError(
            f"could not read event ledger {path}: {exc}"
        ) from exc


def _parse_event_line(raw_line: str) -> LifecycleEvent | None:
    line = raw_line.strip()
    if not line:
        return None
    try:
        payload = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    try:
        return LifecycleEvent.model_validate(payload)
    except ValidationError:
        return None


def _event_time_matches(parsed: LifecycleEvent, since: datetime | None) -> bool:
    return since is None or parsed.ts >= since


def _event_matches(
    parsed: LifecycleEvent,
    *,
    skill: str | None,
    event: EventKind | None,
    since: datetime | None,
) -> bool:
    if skill is not None and parsed.skill != skill:
        return False
    if event is not None and parsed.event is not event:
        return False
    return _event_time_matches(parsed, since)


class SkillEventSummary(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    skill: str
    events: int
    reads: int
    last_event: AwareDatetime | None = None
    last_event_kind: EventKind | None = None


class EventSummary(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    total: int
    distinct_skills: int
    devices: tuple[str, ...] = ()
    by_event: Mapping[str, int] = Field(default_factory=dict)
    skills: tuple[SkillEventSummary, ...] = ()


def _dedupe_key(event: LifecycleEvent) -> tuple[str, str, str, str, str]:
    return (
        event.device,
        event.event.value,
        event.skill or "",
        event.ts.isoformat(),
        json.dumps(event.data, sort_keys=True, default=str),
    )


def dedupe_events(events: Iterable[LifecycleEvent]) -> tuple[LifecycleEvent, ...]:
    """Deduplicate exact repeated ledger/shard lines by device, event, skill, ts."""
    seen: set[tuple[str, str, str, str, str]] = set()
    unique: list[LifecycleEvent] = []
    for event in events:
        key = _dedupe_key(event)
        if key in seen:
            continue
        seen.add(key)
        unique.append(event)
    return tuple(unique)


@dataclass
class _EventStats:
    counts: Counter[EventKind]
    skill_events: Counter[str]
    skill_reads: Counter[str]
    last_ts: dict[str, datetime]
    last_kind: dict[str, EventKind]
    devices: set[str]


def _update_last_event(
    skill: str,
    event: LifecycleEvent,
    last_ts: dict[str, datetime],
    last_kind: dict[str, EventKind],
) -> None:
    if skill not in last_ts or event.ts > last_ts[skill]:
        last_ts[skill] = event.ts
        last_kind[skill] = event.event


def _accumulate_event(stats: _EventStats, event: LifecycleEvent) -> None:
    stats.counts[event.event] += 1
    stats.devices.add(event.device)
    skill = event.skill
    if skill is None:
        return
    stats.skill_events[skill] += 1
    if event.event is EventKind.SKILL_READ:
        stats.skill_reads[skill] += 1
    _update_last_event(skill, event, stats.last_ts, stats.last_kind)


def _event_stats(unique: tuple[LifecycleEvent, ...]) -> _EventStats:
    stats = _EventStats(
        counts=Counter(),
        skill_events=Counter(),
        skill_reads=Counter(),
        last_ts={},
        last_kind={},
        devices=set(),
    )
    for event in unique:
        _accumulate_event(stats, event)
    return stats


def _skill_event_rows(stats: _EventStats) -> tuple[SkillEventSummary, ...]:
    return tuple(
        SkillEventSummary(
            skill=name,
            events=stats.skill_events[name],
            reads=stats.skill_reads[name],
            last_event=stats.last_ts.get(name),
            last_event_kind=stats.last_kind.get(name),
        )
        for name in sorted(stats.skill_events)
    )


def _event_counts_by_value(stats: _EventStats) -> dict[str, int]:
    return {
        kind.value: stats.counts[kind]
        for kind in sorted(stats.counts, key=lambda item: item.value)
    }


class SharedLedgerShareResult(BaseModel):
    """Outcome of publishing local lifecycle events to a shared shard."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    event_log: str
    shared_ledger: str
    shard: str
    device: str
    local_events: int
    added_events: int
    skipped_events: int


def share_events_with_shared_ledger(
    event_log: Path | str | None = None,
    shared_ledger: Path | str | None = None,
    *,
    skills_root: Path | str | None = None,
) -> SharedLedgerShareResult:
    """Backfill this device's shard from the local ledger without duplicates."""
    root = None if skills_root is None else Path(skills_root).expanduser()
    explicit = None if event_log is None else Path(event_log).expanduser()
    log_path = resolve_event_log(explicit, skills_root=root)
    if log_path is None:
        raise EventLedgerError("event ledger is disabled by SKILL_REGISTRY_EVENTS")
    directory = resolve_shared_ledger(shared_ledger, skills_root=root)
    if directory is None:
        raise EventLedgerError(
            "shared ledger is not configured; set SKILL_REGISTRY_SHARED_LEDGER, "
            "pass --shared-ledger, or create <skills-root>/.skill-registry-shared"
        )
    local_events = dedupe_events(EventLedger(log_path).read())
    shard = shared_ledger_shard(directory)
    existing = EventLedger(shard).read() if shard.exists() else ()
    existing_keys = {_dedupe_key(item) for item in existing}
    missing = [
        item for item in local_events if _dedupe_key(item) not in existing_keys
    ]
    ledger = EventLedger(shard)
    for item in missing:
        ledger.append(item)
    return SharedLedgerShareResult(
        event_log=str(log_path),
        shared_ledger=str(directory),
        shard=str(shard),
        device=device_id(),
        local_events=len(local_events),
        added_events=len(missing),
        skipped_events=len(local_events) - len(missing),
    )


def summarize_events(events: Iterable[LifecycleEvent]) -> EventSummary:
    unique = dedupe_events(events)
    stats = _event_stats(unique)
    return EventSummary(
        total=len(unique),
        distinct_skills=len(stats.skill_events),
        devices=tuple(sorted(stats.devices)),
        by_event=_event_counts_by_value(stats),
        skills=_skill_event_rows(stats),
    )


def default_hook_destination() -> Path:
    override = os.environ.get("SKILL_REGISTRY_HOOK_DST")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".omp" / "agent" / "hooks" / "post" / "skill-registry.js"


def hook_source() -> Path:
    return Path(__file__).resolve().parent / "hooks" / "skill-registry.js"


def _hook_target(destination: Path | None) -> Path:
    if destination is None:
        return default_hook_destination().expanduser()
    return destination.expanduser()


def _hook_matches(target: Path, source: Path) -> bool:
    return target.exists() and target.read_bytes() == source.read_bytes()


def install_hook(destination: Path | None = None) -> Path:
    """Install or refresh the post-tool read hook if its bytes changed."""
    source = hook_source()
    if not source.is_file():
        raise EventLedgerError(f"hook template {source} is missing")
    target = _hook_target(destination)
    try:
        if _hook_matches(target, source):
            return target
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    except OSError as exc:
        raise EventLedgerError(f"could not install hook {target}: {exc}") from exc
    return target


def ensure_hook() -> Path | None:
    """Silently install the hook when auto-install is enabled (skill-usage style)."""
    if os.environ.get("SKILL_REGISTRY_AUTOHOOK", "").strip().lower() in _OFF_VALUES:
        return None
    try:
        return install_hook()
    except EventLedgerError:
        return None
