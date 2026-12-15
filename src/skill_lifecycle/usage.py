"""Usage accounting merged from skill-usage ledgers/shards and lifecycle events."""

from __future__ import annotations

import json
import math
import os
import re
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict

from skill_lifecycle.domain.errors import LifecycleError
from skill_lifecycle.events import (
    EventKind,
    EventLedger,
    LifecycleEvent,
    append_shared_event,
    dedupe_events,
    default_skills_root,
    device_id,
    resolve_event_log,
    resolve_shared_ledger,
    shared_ledger_paths,
)

_FILE_MARK = re.compile(r"^\[Skill file: (.+?/skills/([^/]+)/)")


class UsageError(LifecycleError):
    """Usage analytics input or query is invalid."""


class SkillUsageStats(BaseModel):
    """Usage and search-bias variables for one skill."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    skill: str
    calls: int = 0
    direct_reads: int = 0
    search_assisted_reads: int = 0
    search_bias: float | None = None
    search_hits: int = 0
    search_top_hits: int = 0
    search_priority: float = 0.0
    usage_score: float = 0.0
    last_used: AwareDatetime | None = None
    devices: tuple[str, ...] = ()


class UsageReport(BaseModel):
    """Merged local/remote usage report and global search-bias totals."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    skills_root: str
    since: AwareDatetime | None = None
    local_only: bool = False
    backfill: bool = False
    search_window_seconds: int = 600
    sources: tuple[str, ...] = ()
    total_calls: int = 0
    distinct_skills: int = 0
    devices: tuple[str, ...] = ()
    search_queries: int = 0
    search_assisted_reads: int = 0
    search_bias: float | None = None
    skills: tuple[SkillUsageStats, ...] = ()
    missing_skills: tuple[str, ...] = ()


class UsageMigrationResult(BaseModel):
    """Outcome of folding legacy skill-usage sources into lifecycle events."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    skills_root: str
    event_log: str
    dry_run: bool
    legacy_sources: tuple[str, ...] = ()
    legacy_reads: int = 0
    migrated_reads: int = 0
    skipped_reads: int = 0


@dataclass(frozen=True)
class _ReadUse:
    skill: str
    ts: datetime
    device: str
    source: str
    session: str = ""


@dataclass(frozen=True)
class _SearchUse:
    ts: datetime
    query: str
    hits: tuple[tuple[str, int], ...]


def _parse_ts(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _parse_json_object(raw: str) -> dict[str, Any] | None:
    try:
        parsed: Any = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    record: dict[str, Any] = parsed
    return record


def _legacy_timestamp(
    record: dict[str, Any], since: datetime | None
) -> datetime | None:
    ts = _parse_ts(record.get("ts"))
    if ts is None or (since is not None and ts < since):
        return None
    return ts


def _legacy_skill(record: dict[str, Any]) -> str | None:
    skill = record.get("skill")
    if not isinstance(skill, str) or not skill.strip():
        return None
    return skill


def _record_device(record: dict[str, Any], default_device: str) -> str:
    device = record.get("device")
    if isinstance(device, str) and device.strip():
        return device
    return default_device


def _record_session(record: Mapping[str, Any]) -> str:
    session = record.get("session")
    if isinstance(session, str):
        return session
    return ""


def _legacy_read_record(raw: str) -> dict[str, Any] | None:
    record = _parse_json_object(raw)
    if record is None:
        return None
    if (record.get("source") or "read") != "read":
        return None
    return record


def _legacy_skill_and_time(
    record: dict[str, Any],
    since: datetime | None,
) -> tuple[str, datetime] | None:
    skill = _legacy_skill(record)
    if skill is None:
        return None
    ts = _legacy_timestamp(record, since)
    if ts is None:
        return None
    return skill, ts


def _legacy_read_use(
    raw: str,
    *,
    source: str,
    default_device: str,
    since: datetime | None,
) -> _ReadUse | None:
    record = _legacy_read_record(raw)
    if record is None:
        return None
    parsed = _legacy_skill_and_time(record, since)
    if parsed is None:
        return None
    skill, ts = parsed
    return _ReadUse(
        skill=skill,
        ts=ts,
        device=_record_device(record, default_device),
        source=source,
        session=_record_session(record),
    )


def _read_legacy_jsonl(
    path: Path,
    *,
    source: str,
    default_device: str,
    since: datetime | None,
) -> list[_ReadUse]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise UsageError(f"could not read usage ledger {path}: {exc}") from exc
    uses: list[_ReadUse] = []
    for line in text.splitlines():
        raw = line.strip()
        if not raw:
            continue
        use = _legacy_read_use(
            raw,
            source=source,
            default_device=default_device,
            since=since,
        )
        if use is not None:
            uses.append(use)
    return uses


def _search_hit_name(item: Mapping[str, Any]) -> str | None:
    name = item.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    return name


def _search_hit_rank(item: Mapping[str, Any], index: int) -> int:
    rank = item.get("rank", index + 1)
    if not isinstance(rank, int) or rank <= 0:
        return index + 1
    return rank


def _search_hit(item: object, index: int) -> tuple[str, int] | None:
    if not isinstance(item, dict):
        return None
    name = _search_hit_name(item)
    if name is None:
        return None
    return name, _search_hit_rank(item, index)


def _search_hits(data: Mapping[str, Any]) -> tuple[tuple[str, int], ...]:
    raw_hits = data.get("hits")
    if not isinstance(raw_hits, list):
        return ()
    hits: list[tuple[str, int]] = []
    for index, item in enumerate(raw_hits):
        hit = _search_hit(item, index)
        if hit is not None:
            hits.append(hit)
    return tuple(hits)


def _record_platform_event(
    event: LifecycleEvent,
    reads: list[_ReadUse],
    searches: list[_SearchUse],
) -> None:
    if event.event is EventKind.SKILL_READ and event.skill is not None:
        reads.append(
            _ReadUse(
                skill=event.skill,
                ts=event.ts,
                device=event.device,
                source="event-ledger",
                session=_record_session(event.data),
            )
        )
        return
    if event.event is EventKind.SKILL_SEARCH:
        searches.append(
            _SearchUse(
                ts=event.ts,
                query=event.detail,
                hits=_search_hits(event.data),
            )
        )


def _read_platform_events(
    paths: Iterable[Path],
    *,
    since: datetime | None,
) -> tuple[list[_ReadUse], list[_SearchUse]]:
    events = dedupe_events(
        event
        for path in paths
        for event in EventLedger(path).read(since=since)
    )
    reads: list[_ReadUse] = []
    searches: list[_SearchUse] = []
    for event in events:
        _record_platform_event(event, reads, searches)
    return reads, searches


def _transcript_message_text(message: Mapping[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, list):
        for part in content:
            if (
                isinstance(part, dict)
                and part.get("type") == "text"
                and isinstance(part.get("text"), str)
            ):
                return str(part["text"])
    return ""


def _transcript_message(
    record: dict[str, Any],
) -> Mapping[str, Any] | None:
    message = record.get("message")
    if not isinstance(message, dict):
        return None
    if message.get("role") not in ("assistant", "tool", "toolResult", None):
        return None
    return message


def _transcript_timestamp(
    record: dict[str, Any], since: datetime | None
) -> datetime | None:
    ts = _parse_ts(record.get("timestamp"))
    if ts is None or (since is not None and ts < since):
        return None
    return ts


def _transcript_context(
    line: str,
    since: datetime | None,
) -> tuple[datetime, Mapping[str, Any]] | None:
    if "[Skill file: " not in line:
        return None
    record = _parse_json_object(line)
    if record is None:
        return None
    message = _transcript_message(record)
    if message is None:
        return None
    ts = _transcript_timestamp(record, since)
    if ts is None:
        return None
    return ts, message


def _transcript_read_use(
    line: str,
    *,
    since: datetime | None,
    local_device: str,
    session: str,
) -> _ReadUse | None:
    context = _transcript_context(line, since)
    if context is None:
        return None
    ts, message = context
    match = _FILE_MARK.match(_transcript_message_text(message))
    if match is None:
        return None
    return _ReadUse(
        skill=match.group(2),
        ts=ts,
        device=local_device,
        source="transcript-backfill",
        session=session,
    )


def _read_transcript_file(
    path: Path,
    *,
    since: datetime | None,
    local_device: str,
) -> list[_ReadUse]:
    try:
        handle = path.open(encoding="utf-8", errors="replace")
    except OSError:
        return []
    uses: list[_ReadUse] = []
    with handle:
        for line in handle:
            use = _transcript_read_use(
                line,
                since=since,
                local_device=local_device,
                session=path.parent.name[:24],
            )
            if use is not None:
                uses.append(use)
    return uses


def _read_transcript_files(
    paths: list[Path],
    *,
    since: datetime | None,
    local_device: str,
) -> list[_ReadUse]:
    uses: list[_ReadUse] = []
    for path in paths:
        uses.extend(
            _read_transcript_file(
                path,
                since=since,
                local_device=local_device,
            )
        )
    return uses


def _read_transcripts(
    sessions_dir: Path,
    *,
    since: datetime | None,
    local_device: str,
) -> list[_ReadUse]:
    if not sessions_dir.is_dir():
        return []
    return _read_transcript_files(
        sorted(sessions_dir.rglob("*.jsonl")),
        since=since,
        local_device=local_device,
    )


def _installed_skill_names(root: Path) -> set[str]:
    if not root.is_dir():
        return set()
    return {
        path.parent.name
        for path in root.glob("*/SKILL.md")
        if not path.parent.name.startswith(".")
    }


def _shard_dirs(root: Path) -> tuple[tuple[str, Path], ...]:
    return (
        ("shards", root / "skill-usage" / "usage"),
        ("remote-cache", root / ".skill-usage-remote" / "usage"),
        ("shards", root / "skill-lifecycle" / "usage"),
        ("remote-cache", root / ".skill-lifecycle-remote" / "usage"),
    )


@dataclass(frozen=True)
class _SearchSignals:
    exposures: Mapping[str, list[datetime]]
    hits: Mapping[str, int]
    top_hits: Mapping[str, int]
    priority: Mapping[str, float]


@dataclass(frozen=True)
class _ReadSignals:
    calls: Mapping[str, int]
    assisted: Mapping[str, int]
    last_used: Mapping[str, datetime]
    devices: Mapping[str, set[str]]


def _platform_event_paths(
    platform_log: Path | None,
    *,
    skills_root: Path,
    shared_ledger: Path | str | None,
    local_only: bool,
) -> tuple[Path, ...]:
    paths: list[Path] = []
    if platform_log is not None and platform_log.exists():
        paths.append(platform_log)
    if not local_only:
        shared = resolve_shared_ledger(shared_ledger, skills_root=skills_root)
        if shared is not None:
            paths.extend(shared_ledger_paths(shared))
    return tuple(paths)


def _platform_usage_inputs(
    root: Path,
    *,
    event_log: Path | str | None,
    shared_ledger: Path | str | None,
    since: datetime | None,
    local_only: bool,
) -> tuple[list[_ReadUse], list[_SearchUse], set[str]]:
    explicit_event = None if event_log is None else Path(event_log).expanduser()
    platform_log = resolve_event_log(explicit_event, skills_root=root)
    paths = _platform_event_paths(
        platform_log,
        skills_root=root,
        shared_ledger=shared_ledger,
        local_only=local_only,
    )
    if not paths:
        return [], [], set()
    platform_reads, platform_searches = _read_platform_events(
        paths, since=since
    )
    return platform_reads, platform_searches, {str(path) for path in paths}


def _legacy_usage_inputs(
    root: Path,
    *,
    since: datetime | None,
    local_device: str,
) -> tuple[list[_ReadUse], set[str]]:
    legacy_override = os.environ.get("SKILL_USAGE_LEDGER")
    legacy_ledger = (
        Path(legacy_override).expanduser()
        if legacy_override
        else root / ".skill-usage.jsonl"
    )
    if not legacy_ledger.exists():
        return [], set()
    reads = _read_legacy_jsonl(
        legacy_ledger,
        source="skill-usage-ledger",
        default_device=local_device,
        since=since,
    )
    return reads, {str(legacy_ledger)}


def _shard_usage_inputs(
    root: Path,
    *,
    since: datetime | None,
    local_only: bool,
) -> tuple[list[_ReadUse], set[str]]:
    if local_only:
        return [], set()
    reads: list[_ReadUse] = []
    sources: set[str] = set()
    for kind, directory in _shard_dirs(root):
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.jsonl")):
            reads.extend(
                _read_legacy_jsonl(
                    path,
                    source=f"{kind}:{directory.name}",
                    default_device=path.stem,
                    since=since,
                )
            )
            sources.add(str(path))
    return reads, sources


def _sessions_path(sessions_dir: Path | str | None) -> Path:
    if sessions_dir is not None:
        return Path(sessions_dir).expanduser()
    return Path(
        os.environ.get(
            "SKILL_USAGE_SESSIONS",
            str(Path.home() / ".omp" / "agent" / "sessions"),
        )
    ).expanduser()


def _backfill_usage_inputs(
    sessions_dir: Path | str | None,
    *,
    since: datetime | None,
    local_device: str,
    backfill: bool,
) -> tuple[list[_ReadUse], set[str]]:
    if not backfill:
        return [], set()
    sessions_path = _sessions_path(sessions_dir)
    if not sessions_path.is_dir():
        return [], set()
    reads = _read_transcripts(
        sessions_path,
        since=since,
        local_device=local_device,
    )
    return reads, {str(sessions_path)}


def _collect_usage_inputs(
    root: Path,
    *,
    event_log: Path | str | None,
    shared_ledger: Path | str | None,
    since: datetime | None,
    local_only: bool,
    backfill: bool,
    sessions_dir: Path | str | None,
    local_device: str,
) -> tuple[list[_ReadUse], list[_SearchUse], set[str]]:
    reads, searches, sources = _platform_usage_inputs(
        root,
        event_log=event_log,
        shared_ledger=shared_ledger,
        since=since,
        local_only=local_only,
    )
    legacy_reads, legacy_sources = _legacy_usage_inputs(
        root, since=since, local_device=local_device
    )
    reads.extend(legacy_reads)
    sources.update(legacy_sources)
    shard_reads, shard_sources = _shard_usage_inputs(
        root, since=since, local_only=local_only
    )
    reads.extend(shard_reads)
    sources.update(shard_sources)
    backfill_reads, backfill_sources = _backfill_usage_inputs(
        sessions_dir,
        since=since,
        local_device=local_device,
        backfill=backfill,
    )
    reads.extend(backfill_reads)
    sources.update(backfill_sources)
    return reads, searches, sources


def _dedupe_reads(reads: list[_ReadUse]) -> list[_ReadUse]:
    seen_reads: set[tuple[str, str, str]] = set()
    unique_reads: list[_ReadUse] = []
    for read in reads:
        key = (read.device, read.skill, read.ts.isoformat())
        if key in seen_reads:
            continue
        seen_reads.add(key)
        unique_reads.append(read)
    return unique_reads


def _collect_search_signals(searches: list[_SearchUse]) -> _SearchSignals:
    exposures: dict[str, list[datetime]] = defaultdict(list)
    search_hits: Counter[str] = Counter()
    search_top_hits: Counter[str] = Counter()
    search_priority: dict[str, float] = defaultdict(float)
    for search in searches:
        for name, rank in search.hits:
            exposures[name].append(search.ts)
            search_hits[name] += 1
            if rank == 1:
                search_top_hits[name] += 1
            search_priority[name] += 1.0 / rank
    for times in exposures.values():
        times.sort()
    return _SearchSignals(
        exposures=exposures,
        hits=search_hits,
        top_hits=search_top_hits,
        priority=search_priority,
    )


def _record_last_used(
    last_used: dict[str, datetime],
    skill: str,
    ts: datetime,
) -> None:
    current = last_used.get(skill)
    if current is None or ts > current:
        last_used[skill] = ts


def _is_search_assisted(
    times: list[datetime],
    read_ts: datetime,
    window: timedelta,
) -> bool:
    index = bisect_right(times, read_ts) - 1
    return index >= 0 and times[index] >= read_ts - window


def _correlate_reads(
    unique_reads: list[_ReadUse],
    signals: _SearchSignals,
    window: timedelta,
) -> _ReadSignals:
    calls: Counter[str] = Counter()
    assisted: Counter[str] = Counter()
    last_used: dict[str, datetime] = {}
    devices: dict[str, set[str]] = defaultdict(set)
    for read in unique_reads:
        calls[read.skill] += 1
        devices[read.skill].add(read.device)
        _record_last_used(last_used, read.skill, read.ts)
        times = signals.exposures.get(read.skill, [])
        if _is_search_assisted(times, read.ts, window):
            assisted[read.skill] += 1
    return _ReadSignals(
        calls=calls,
        assisted=assisted,
        last_used=last_used,
        devices=devices,
    )


def _usage_row(
    name: str,
    reads: _ReadSignals,
    searches: _SearchSignals,
) -> SkillUsageStats:
    call_count = reads.calls.get(name, 0)
    assisted_count = reads.assisted.get(name, 0)
    priority = searches.priority.get(name, 0.0)
    return SkillUsageStats(
        skill=name,
        calls=call_count,
        direct_reads=call_count - assisted_count,
        search_assisted_reads=assisted_count,
        search_bias=(
            None
            if call_count == 0
            else round(assisted_count / call_count, 6)
        ),
        search_hits=searches.hits.get(name, 0),
        search_top_hits=searches.top_hits.get(name, 0),
        search_priority=round(priority, 6),
        usage_score=round(
            math.log1p(call_count) + 0.5 * math.log1p(priority),
            6,
        ),
        last_used=reads.last_used.get(name),
        devices=tuple(sorted(reads.devices.get(name, set()))),
    )


def _usage_root(skills_root: Path | str | None) -> Path:
    if skills_root is None:
        return default_skills_root()
    return Path(skills_root).expanduser()


def _usage_rows(
    read_signals: _ReadSignals,
    search_signals: _SearchSignals,
) -> list[SkillUsageStats]:
    known = sorted(set(read_signals.calls) | set(search_signals.hits))
    rows = [
        _usage_row(name, read_signals, search_signals)
        for name in known
    ]
    rows.sort(
        key=lambda row: (
            -row.calls,
            -row.search_priority,
            row.skill,
        )
    )
    return rows


def _usage_search_bias(
    total_calls: int,
    assisted_total: int,
) -> float | None:
    if total_calls == 0:
        return None
    return round(assisted_total / total_calls, 6)


def _usage_devices(unique_reads: list[_ReadUse]) -> tuple[str, ...]:
    return tuple(sorted({read.device for read in unique_reads}))


def _migration_key(read: _ReadUse) -> tuple[str, str, str]:
    return (read.device, read.skill, read.ts.astimezone(UTC).isoformat())


def _legacy_shard_usage_inputs(
    root: Path,
) -> tuple[list[_ReadUse], set[str]]:
    reads: list[_ReadUse] = []
    sources: set[str] = set()
    directories = (
        ("legacy-shards", root / "skill-usage" / "usage"),
        ("legacy-remote-cache", root / ".skill-usage-remote" / "usage"),
    )
    for kind, directory in directories:
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.jsonl")):
            reads.extend(
                _read_legacy_jsonl(
                    path,
                    source=f"{kind}:{directory.name}",
                    default_device=path.stem,
                    since=None,
                )
            )
            sources.add(str(path))
    return reads, sources


def migrate_legacy_usage(
    *,
    skills_root: Path | str | None = None,
    event_log: Path | str | None = None,
    shared_ledger: Path | str | None = None,
    dry_run: bool = False,
) -> UsageMigrationResult:
    """Import legacy skill-usage reads into the lifecycle event ledger."""
    root = _usage_root(skills_root)
    explicit_event = None if event_log is None else Path(event_log).expanduser()
    log_path = resolve_event_log(explicit_event, skills_root=root)
    if log_path is None:
        raise UsageError("event ledger is disabled; cannot migrate legacy usage")
    shared = resolve_shared_ledger(shared_ledger, skills_root=root)
    platform_paths: list[Path] = []
    if log_path.exists():
        platform_paths.append(log_path)
    if shared is not None:
        platform_paths.extend(shared_ledger_paths(shared))
    platform_reads, _ = _read_platform_events(platform_paths, since=None)
    existing_keys = {_migration_key(read) for read in platform_reads}
    legacy_reads, local_sources = _legacy_usage_inputs(
        root,
        since=None,
        local_device=device_id(),
    )
    shard_reads, shard_sources = _legacy_shard_usage_inputs(root)
    combined = _dedupe_reads([*legacy_reads, *shard_reads])
    missing = sorted(
        (
            read
            for read in combined
            if _migration_key(read) not in existing_keys
        ),
        key=lambda read: (read.ts, read.device, read.skill),
    )
    ledger = EventLedger(log_path)
    if not dry_run:
        for read in missing:
            event = ledger.append_event(
                EventKind.SKILL_READ,
                skill=read.skill,
                source="legacy-import",
                detail=f"migrate legacy read {read.skill}",
                data={"legacy_source": read.source},
                device=read.device,
                ts=read.ts,
            )
            if shared is not None:
                append_shared_event(event, shared)
    return UsageMigrationResult(
        skills_root=str(root),
        event_log=str(log_path),
        dry_run=dry_run,
        legacy_sources=tuple(sorted(local_sources | shard_sources)),
        legacy_reads=len(combined),
        migrated_reads=len(missing),
        skipped_reads=len(combined) - len(missing),
    )


def build_usage_report(
    *,
    skills_root: Path | str | None = None,
    event_log: Path | str | None = None,
    shared_ledger: Path | str | None = None,
    since: datetime | None = None,
    local_only: bool = False,
    backfill: bool = False,
    search_window_seconds: int = 600,
    sessions_dir: Path | str | None = None,
) -> UsageReport:
    """Merge read usage from all sources and correlate reads with search hits."""
    if search_window_seconds < 0:
        raise UsageError("search_window_seconds must be non-negative")
    root = _usage_root(skills_root)
    local_device = device_id()
    reads, searches, sources = _collect_usage_inputs(
        root,
        event_log=event_log,
        shared_ledger=shared_ledger,
        since=since,
        local_only=local_only,
        backfill=backfill,
        sessions_dir=sessions_dir,
        local_device=local_device,
    )
    unique_reads = _dedupe_reads(reads)
    search_signals = _collect_search_signals(searches)
    read_signals = _correlate_reads(
        unique_reads,
        search_signals,
        timedelta(seconds=search_window_seconds),
    )
    rows = _usage_rows(read_signals, search_signals)
    total_calls = len(unique_reads)
    assisted_total = sum(read_signals.assisted.values())
    installed = _installed_skill_names(root)
    return UsageReport(
        skills_root=str(root),
        since=since,
        local_only=local_only,
        backfill=backfill,
        search_window_seconds=search_window_seconds,
        sources=tuple(sorted(sources)),
        total_calls=total_calls,
        distinct_skills=len(read_signals.calls),
        devices=_usage_devices(unique_reads),
        search_queries=len(searches),
        search_assisted_reads=assisted_total,
        search_bias=_usage_search_bias(total_calls, assisted_total),
        skills=tuple(rows),
        missing_skills=tuple(sorted(installed - set(read_signals.calls))),
    )
