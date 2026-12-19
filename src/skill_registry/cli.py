"""Command-line interface for SkillRegistry."""

from __future__ import annotations

import argparse
import json
import shlex
import sqlite3
import sys
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from pydantic import ValidationError

from skill_registry.agents import (
    AgentSyncReport,
    plan_agent_roots,
    sync_agent_roots,
)
from skill_registry.analytics.errors import AnalyticsError
from skill_registry.analytics.ingest import ingest_directory
from skill_registry.analytics.models import IngestResult, QuarantineRow
from skill_registry.analytics.report import (
    ReportOutcome,
    build_analysis,
    write_report,
)
from skill_registry.analytics.store import AnalysisStore, plan_migration
from skill_registry.audit import AuditReport, build_audit_report
from skill_registry.cli_extension import (
    add_agentopt_commands,
    add_automation_commands,
    add_evolution_commands,
    add_runtime_commands,
)
from skill_registry.cli_interop import add_interop_commands
from skill_registry.discovery import DiscoveryReport, discover_skills
from skill_registry.domain.errors import LifecycleError
from skill_registry.domain.evaluation import RunConfig, UpgradeComparison
from skill_registry.domain.model import ModelProfile
from skill_registry.domain.operation import MergePlan, OperationKind, SplitPlan
from skill_registry.domain.resolver import AdapterPolicy
from skill_registry.domain.revision import (
    ApprovalDecision,
    AssetKind,
    ValidationOutcome,
)
from skill_registry.domain.workflow import WorkflowDefinition
from skill_registry.events import (
    EventKind,
    EventLedger,
    EventLedgerError,
    EventSummary,
    LifecycleEvent,
    SkillEventSummary,
    append_shared_event,
    create_event,
    default_skills_root,
    ensure_hook,
    install_hook,
    parse_since,
    read_ledger_events,
    resolve_event_log,
    resolve_shared_ledger,
    share_events_with_shared_ledger,
    summarize_events,
)
from skill_registry.execution.harness import SubprocessHarness
from skill_registry.execution.models import TaskSet
from skill_registry.execution.records import validate_run_id, write_case_records
from skill_registry.execution.tasksets import load_task_set
from skill_registry.execution.upgrade import (
    ExecutionError,
    UpgradePlan,
    UpgradeResult,
    UpgradeRunner,
)
from skill_registry.installed import (
    InstalledSkillsError,
    SyncResult,
    sync_installed,
)
from skill_registry.interop.acp_harness import (
    AcpHarness,
    Grader,
    MultiGrader,
    PermissionPolicy,
)
from skill_registry.library_bootstrap import install_library_bootstrap
from skill_registry.library_repo import (
    install_library_bootstrap_in_repo,
    sync_shared_ledger_repo,
)
from skill_registry.merge import MergeOutcome, MergeService, SplitOutcome
from skill_registry.optimization import (
    OptimizationError,
    OptimizationService,
    SkillOptimizationOutcome,
    SubprocessOptimizer,
    WorkflowOptimizationOutcome,
)
from skill_registry.prompt_service import (
    PromptImportResult,
    PromptNotFoundError,
    PromptService,
    PromptServiceError,
)
from skill_registry.review import diff_versions, render_diff
from skill_registry.routing import SkillRouteHit, VisibilityMode, search_skills
from skill_registry.service import (
    ImportResult,
    SkillNotFoundError,
    SkillService,
    SkillServiceError,
)
from skill_registry.spec.bundle import (
    ParsedSkill,
    build_skill_definition,
    parse_skill_bundle,
)
from skill_registry.spec.filesystem import load_prompt_directory, load_skill_directory
from skill_registry.spec.prompt import parse_prompt_bundle
from skill_registry.spec.workflow import (
    load_workflow_path,
    parse_workflow_bundle,
)
from skill_registry.storage.git import GitContentStore
from skill_registry.storage.records import (
    PromptRecord,
    RecordStatus,
    SkillRecord,
    WorkflowRecord,
)
from skill_registry.storage.sqlite import SqliteMetadataRegistry
from skill_registry.storage.traces import DirectoryTraceStore
from skill_registry.timers import ensure_sync_timer, install_sync_timer
from skill_registry.usage import (
    SkillUsageStats,
    UsageError,
    UsageReport,
    build_usage_report,
    migrate_legacy_usage,
)
from skill_registry.visualization import VisualizationResult, write_dashboard
from skill_registry.workflow_service import (
    WorkflowImportResult,
    WorkflowNotFoundError,
    WorkflowService,
    WorkflowServiceError,
)

_DEFAULT_REPO = Path(".skill-registry/repo")
_DEFAULT_DATABASE = Path(".skill-registry/registry.db")
_DEFAULT_ANALYSIS_DATABASE = Path(".skill-registry/analysis.db")
_DEFAULT_REPORT_DIR = Path(".skill-registry/report")
_DEFAULT_DASHBOARD = Path(".skill-registry/dashboard.html")


@contextmanager
def _open_platform(
    repo: Path, database: Path
) -> Iterator[tuple[GitContentStore, SqliteMetadataRegistry]]:
    database.parent.mkdir(parents=True, exist_ok=True)
    store = GitContentStore(repo)
    store.init()
    registry = SqliteMetadataRegistry(database)
    try:
        yield store, registry
    finally:
        registry.close()


@contextmanager
def _open_service(repo: Path, database: Path) -> Iterator[SkillService]:
    with _open_platform(repo, database) as (store, registry):
        yield SkillService(store, registry)


@contextmanager
def _open_merge(repo: Path, database: Path) -> Iterator[MergeService]:
    with _open_platform(repo, database) as (store, registry):
        yield MergeService(store, registry)


@contextmanager
def _open_registry(database: Path) -> Iterator[SqliteMetadataRegistry]:
    database.parent.mkdir(parents=True, exist_ok=True)
    registry = SqliteMetadataRegistry(database)
    try:
        yield registry
    finally:
        registry.close()


@contextmanager
def _open_workflow_service(
    repo: Path, database: Path
) -> Iterator[WorkflowService]:
    with _open_platform(repo, database) as (store, registry):
        yield WorkflowService(store, registry)


@contextmanager
def _open_prompt_service(
    repo: Path, database: Path
) -> Iterator[PromptService]:
    with _open_platform(repo, database) as (store, registry):
        yield PromptService(store, registry)


@contextmanager
def _open_optimization(
    repo: Path, database: Path
) -> Iterator[OptimizationService]:
    with _open_platform(repo, database) as (store, registry):
        yield OptimizationService(store, registry)


def _emit_event(
    event: EventKind,
    skill: str | None,
    *,
    detail: str = "",
    data: Mapping[str, Any] | None = None,
    source: str = "cli",
    skills_root: Path | None = None,
    event_log: Path | None = None,
    shared_ledger: Path | None = None,
) -> None:
    if event_log is not None:
        path: Path | None = event_log.expanduser()
    else:
        path = resolve_event_log(skills_root=skills_root)
    shared = resolve_shared_ledger(shared_ledger, skills_root=skills_root)
    if path is None and shared is None:
        return
    try:
        created = create_event(
            event,
            skill=skill,
            source=source,
            detail=detail,
            data=data,
        )
        if path is not None:
            EventLedger(path).append(created)
        if shared is not None:
            append_shared_event(created, shared)
    except LifecycleError:
        return


def _resolved_skills_root(args: argparse.Namespace) -> Path:
    raw = args.skills_root
    return default_skills_root() if raw is None else raw.expanduser()


def _sync_backend(
    args: argparse.Namespace,
) -> tuple[GitContentStore | None, SqliteMetadataRegistry | None]:
    if not (args.apply and not args.dry_run):
        return None, None
    args.database.parent.mkdir(parents=True, exist_ok=True)
    content_store = GitContentStore(args.repo)
    content_store.init()
    registry = SqliteMetadataRegistry(args.database)
    return content_store, registry


def _sync_payload(result: SyncResult) -> dict[str, object]:
    return {
        "skills_root": str(result.skills_root),
        "dry_run": result.dry_run,
        "scanned": result.scanned,
        "valid": result.valid,
        "invalid": result.invalid,
        "events": [event.model_dump(mode="json") for event in result.events],
        "imported": [asdict(item) for item in result.imported],
        "errors": list(result.errors),
    }


def _print_sync_events(result: SyncResult) -> None:
    for event in result.events:
        print(f"{event.event.value}\t{event.skill or '-'}\t{event.detail}")


def _print_sync_imports(result: SyncResult) -> None:
    for item in result.imported:
        print(
            f"staged: {item.skill}@{item.version} "
            f"({item.status}, {item.commit_sha[:12]})"
        )


def _print_sync_errors(result: SyncResult) -> None:
    for error in result.errors:
        print(f"error: {error}", file=sys.stderr)


def _print_sync_text(result: SyncResult) -> None:
    print(f"skills_root: {result.skills_root}")
    print(
        f"scanned={result.scanned} valid={result.valid} "
        f"invalid={result.invalid}"
    )
    print(f"new_events={len(result.events)} imported={len(result.imported)}")
    _print_sync_events(result)
    _print_sync_imports(result)
    _print_sync_errors(result)


def _print_sync_result(result: SyncResult, args: argparse.Namespace) -> None:
    if args.json:
        print(json.dumps(_sync_payload(result), indent=2, sort_keys=True))
        return
    if args.quiet:
        return
    _print_sync_text(result)


def _existing_skills_root(args: argparse.Namespace) -> Path:
    root = _resolved_skills_root(args)
    if not root.is_dir():
        raise InstalledSkillsError(f"skills root {root} does not exist")
    return root


def _sync_ledger(
    args: argparse.Namespace, root: Path
) -> EventLedger | None:
    event_path = resolve_event_log(args.event_log, skills_root=root)
    return None if event_path is None else EventLedger(event_path)


def _sync_with_backend(
    args: argparse.Namespace,
    root: Path,
    ledger: EventLedger | None,
) -> SyncResult:
    content_store, registry = _sync_backend(args)
    try:
        result = sync_installed(
            root,
            ledger,
            dry_run=args.dry_run,
            apply=args.apply,
            content_store=content_store,
            registry=registry,
            bump=args.bump,
            initial_version=args.initial_version,
        )
    finally:
        if registry is not None:
            registry.close()
    if not args.dry_run:
        shared = resolve_shared_ledger(args.shared_ledger, skills_root=root)
        if shared is not None:
            for event in result.events:
                with suppress(LifecycleError):
                    append_shared_event(event, shared)
    return result


def _sync_exit_code(result: SyncResult) -> int:
    return 1 if result.errors else 0


def _sync(args: argparse.Namespace) -> int:
    root = _existing_skills_root(args)
    ledger = _sync_ledger(args, root)
    if not args.dry_run:
        ensure_hook()
    result = _sync_with_backend(args, root, ledger)
    _print_sync_result(result, args)
    return _sync_exit_code(result)


def _events_ledger(args: argparse.Namespace) -> EventLedger:
    root = _resolved_skills_root(args)
    path = resolve_event_log(args.event_log, skills_root=root)
    if path is None:
        raise EventLedgerError("event ledger is disabled by SKILL_REGISTRY_EVENTS")
    return EventLedger(path)


def _event_samples(
    events: tuple[LifecycleEvent, ...], limit: int
) -> tuple[LifecycleEvent, ...]:
    if not limit:
        return ()
    return events[-limit:]


def _print_events_list_json(
    args: argparse.Namespace,
    ledger: EventLedger,
    events: tuple[LifecycleEvent, ...],
    samples: tuple[LifecycleEvent, ...],
    shared_ledger: Path | None = None,
) -> None:
    print(
        json.dumps(
            {
                "ledger": str(ledger.path),
                "shared_ledger": None
                if shared_ledger is None
                else str(shared_ledger),
                "matching_events": len(events),
                "returned": len(samples),
                "filters": {
                    "skill": args.skill,
                    "event": args.event,
                    "since": args.since,
                },
                "events": [event.model_dump(mode="json") for event in samples],
            },
            indent=2,
            sort_keys=True,
        )
    )


def _print_events_list_text(
    ledger: EventLedger,
    events: tuple[LifecycleEvent, ...],
    samples: tuple[LifecycleEvent, ...],
) -> None:
    print(
        f"ledger={ledger.path} matching_events={len(events)} "
        f"returned={len(samples)}"
    )
    for event in samples:
        print(
            f"{event.ts.isoformat()}\t{event.event.value}\t"
            f"{event.skill or '-'}\t{event.source}\t{event.device}\t"
            f"{event.detail}"
        )
    if not samples:
        print("no matching events")


def _events_list(args: argparse.Namespace) -> int:
    ensure_hook()
    ledger = _events_ledger(args)
    if args.limit < 0:
        raise EventLedgerError("--limit must be non-negative")
    since = parse_since(args.since)
    event_filter = EventKind(args.event) if args.event else None
    shared = resolve_shared_ledger(
        args.shared_ledger, skills_root=_resolved_skills_root(args)
    )
    events = read_ledger_events(
        ledger.path,
        shared,
        skill=args.skill,
        event=event_filter,
        since=since,
    )
    samples = _event_samples(events, args.limit)
    if args.json:
        _print_events_list_json(args, ledger, events, samples, shared)
        return 0
    _print_events_list_text(ledger, events, samples)
    return 0


def _print_events_summary_json(
    ledger: EventLedger,
    summary: EventSummary,
    shared_ledger: Path | None = None,
) -> None:
    print(
        json.dumps(
            {
                "ledger": str(ledger.path),
                "shared_ledger": None
                if shared_ledger is None
                else str(shared_ledger),
                "summary": summary.model_dump(mode="json"),
            },
            indent=2,
            sort_keys=True,
        )
    )


def _event_summary_devices(summary: EventSummary) -> str:
    return ",".join(summary.devices) or "-"


def _event_summary_last(item: SkillEventSummary) -> str:
    if item.last_event is None:
        return "-"
    return item.last_event.isoformat()


def _event_summary_kind(item: SkillEventSummary) -> str:
    if item.last_event_kind is None:
        return "-"
    return item.last_event_kind.value


def _print_event_summary_rows(summary: EventSummary) -> None:
    for item in summary.skills:
        print(
            f"{item.reads}\t{item.events}\t"
            f"{_event_summary_last(item)}\t"
            f"{_event_summary_kind(item)}\t{item.skill}"
        )


def _print_events_summary_text(
    ledger: EventLedger, summary: EventSummary
) -> None:
    devices = _event_summary_devices(summary)
    print(
        f"ledger={ledger.path} events={summary.total} "
        f"distinct_skills={summary.distinct_skills} devices={devices}"
    )
    print("reads\tevents\tlast_event\tlast_kind\tskill")
    _print_event_summary_rows(summary)
    if not summary.skills:
        print("no skill events")


def _events_summary(args: argparse.Namespace) -> int:
    ensure_hook()
    ledger = _events_ledger(args)
    since = parse_since(args.since)
    shared = resolve_shared_ledger(
        args.shared_ledger, skills_root=_resolved_skills_root(args)
    )
    summary = summarize_events(
        read_ledger_events(ledger.path, shared, since=since)
    )
    if args.json:
        _print_events_summary_json(ledger, summary, shared)
        return 0
    _print_events_summary_text(ledger, summary)
    return 0


def _events_install_hook(args: argparse.Namespace) -> int:
    destination = install_hook(args.hook_dest)
    timer = None
    if args.hook_dest is None:
        with suppress(LifecycleError, OSError):
            timer = ensure_sync_timer(
                interval_seconds=args.sync_interval_seconds,
            )
    if args.json:
        payload: dict[str, object] = {"hook": str(destination)}
        if timer is not None:
            payload["timer"] = asdict(timer)
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"hook installed: {destination}")
        if timer is not None:
            print(
                f"timer installed: {timer.timer} enabled={timer.enabled}"
            )
    return 0


def _events_share(args: argparse.Namespace) -> int:
    root = _resolved_skills_root(args)
    result = share_events_with_shared_ledger(
        args.event_log,
        args.shared_ledger,
        skills_root=root,
    )
    if args.json:
        print(
            json.dumps(
                result.model_dump(mode="json"),
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    print(
        f"shared={result.shared_ledger} shard={result.shard} "
        f"local_events={result.local_events} added={result.added_events} "
        f"skipped={result.skipped_events}"
    )
    return 0


def _library_install_bootstrap(args: argparse.Namespace) -> int:
    if args.sync_repo:
        destination, report = install_library_bootstrap_in_repo(
            skills_root=args.skills_root,
            destination=args.destination,
        )
    else:
        destination = install_library_bootstrap(
            skills_root=args.skills_root,
            destination=args.destination,
        )
        report = None
    if args.json:
        payload: dict[str, object] = {"bootstrap": str(destination)}
        if report is not None:
            payload["repo"] = asdict(report)
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"bootstrap installed: {destination}")
        if report is not None:
            for note in report.notes:
                print(f"repo: {note}", file=sys.stderr)
    return 0


def _events_sync(args: argparse.Namespace) -> int:
    root = _resolved_skills_root(args)
    report = sync_shared_ledger_repo(
        skills_root=root,
        shared_ledger=args.shared_ledger,
        event_log=args.event_log,
        pull=not args.no_pull,
        push=not args.no_push,
    )
    if args.json:
        print(json.dumps(asdict(report), indent=2, sort_keys=True))
        return 0
    docs = report.docs
    docs_text = (
        f"readme={docs.readme_changed} svg={docs.svg_changed}"
        if docs is not None
        else "skipped"
    )
    print(
        f"shared={report.shared_ledger} shard={report.shard} "
        f"added={report.added_events} git={report.is_git} "
        f"committed={report.committed} pulled={report.pulled} "
        f"pushed={report.pushed} docs=({docs_text})"
    )
    for note in report.notes:
        print(f"note: {note}", file=sys.stderr)
    return 0


def _events_install_timer(args: argparse.Namespace) -> int:
    report = install_sync_timer(
        interval_seconds=args.interval_seconds,
        unit_dir=args.unit_dir,
        executable=args.executable,
        enable=not args.no_enable,
    )
    if args.json:
        print(json.dumps(asdict(report), indent=2, sort_keys=True))
        return 0
    print(
        f"service={report.service} timer={report.timer} "
        f"enabled={report.enabled}"
    )
    for note in report.notes:
        print(f"note: {note}", file=sys.stderr)
    return 0


def _search_visibility(args: argparse.Namespace) -> VisibilityMode:
    if args.visible:
        return VisibilityMode.VISIBLE
    if args.hidden:
        return VisibilityMode.HIDDEN
    return VisibilityMode.ALL


def _search_usage_weight(args: argparse.Namespace) -> float:
    if not (args.usage_aware or args.usage_weight is not None):
        return 0.0
    weight = 0.25 if args.usage_weight is None else args.usage_weight
    if weight < 0:
        raise UsageError("--usage-weight must be non-negative")
    return weight


def _search_usage_map(
    root: Path,
    event_log: Path | None,
    usage_weight: float,
    shared_ledger: Path | None = None,
) -> dict[str, SkillUsageStats] | None:
    if usage_weight <= 0:
        return None
    usage_report = build_usage_report(
        skills_root=root,
        event_log=event_log,
        shared_ledger=shared_ledger,
    )
    return {item.skill: item for item in usage_report.skills}


def _search_event_data(
    query: str,
    *,
    mode: VisibilityMode,
    top: int,
    usage_weight: float,
    hits: tuple[SkillRouteHit, ...],
) -> dict[str, object]:
    return {
        "query": query,
        "mode": mode.value,
        "top": top,
        "usage_weight": usage_weight,
        "hits": [
            {
                "name": hit.name,
                "score": round(hit.score, 3),
                "rank": index + 1,
                "hidden": hit.hidden,
                "usage_score": round(hit.usage_score, 3),
                "calls": hit.calls,
            }
            for index, hit in enumerate(hits)
        ],
    }


def _search_json_rows(
    hits: tuple[SkillRouteHit, ...],
) -> list[dict[str, object]]:
    return [
        {
            "score": round(hit.score, 3),
            "name": hit.name,
            "hidden": hit.hidden,
            "description": hit.description,
            "usage_score": round(hit.usage_score, 3),
            "calls": hit.calls,
            "search_bias": hit.search_bias,
        }
        for hit in hits
    ]


def _search_line(hit: SkillRouteHit, usage_weight: float) -> str:
    flag = "hidden" if hit.hidden else "visible"
    usage_note = (
        f"  usage={hit.usage_score:.2f} calls={hit.calls}"
        if usage_weight > 0
        else ""
    )
    return (
        f"{hit.score:6.2f}  {hit.name:<34} [{flag}]  "
        f"{hit.description[:110]}{usage_note}"
    )


def _search_query(args: argparse.Namespace) -> tuple[Path, str]:
    root = _resolved_skills_root(args)
    query = " ".join(args.query).strip()
    if not query:
        raise UsageError("search query must not be blank")
    if args.top < 0:
        raise UsageError("--top must be non-negative")
    return root, query


def _emit_search_event(
    args: argparse.Namespace,
    *,
    root: Path,
    query: str,
    mode: VisibilityMode,
    usage_weight: float,
    hits: tuple[SkillRouteHit, ...],
) -> None:
    if args.no_event:
        return
    _emit_event(
        EventKind.SKILL_SEARCH,
        None,
        detail=query,
        data=_search_event_data(
            query,
            mode=mode,
            top=args.top,
            usage_weight=usage_weight,
            hits=hits,
        ),
        skills_root=root,
        event_log=args.event_log,
        shared_ledger=args.shared_ledger,
    )


def _print_search_results(
    args: argparse.Namespace,
    *,
    query: str,
    hits: tuple[SkillRouteHit, ...],
    usage_weight: float,
) -> int:
    if args.json:
        print(
            json.dumps(
                _search_json_rows(hits),
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if not hits:
        print(f"no match for: {query}")
        return 1
    for hit in hits:
        print(_search_line(hit, usage_weight))
    return 0


def _search(args: argparse.Namespace) -> int:
    root, query = _search_query(args)
    mode = _search_visibility(args)
    usage_weight = _search_usage_weight(args)
    usage_map = _search_usage_map(
        root, args.event_log, usage_weight, args.shared_ledger
    )
    hits = search_skills(
        root,
        query,
        top=args.top,
        mode=mode,
        usage=usage_map,
        usage_weight=usage_weight,
    )
    _emit_search_event(
        args,
        root=root,
        query=query,
        mode=mode,
        usage_weight=usage_weight,
        hits=hits,
    )
    return _print_search_results(
        args, query=query, hits=hits, usage_weight=usage_weight
    )


def _sort_usage_by_name(
    skills: tuple[SkillUsageStats, ...],
) -> tuple[SkillUsageStats, ...]:
    return tuple(sorted(skills, key=lambda item: item.skill))


def _sort_usage_by_search_bias(
    skills: tuple[SkillUsageStats, ...],
) -> tuple[SkillUsageStats, ...]:
    return tuple(
        sorted(
            skills,
            key=lambda item: (
                item.search_bias is None,
                -(item.search_bias or 0.0),
                item.skill,
            ),
        )
    )


def _sort_usage_by_usage_score(
    skills: tuple[SkillUsageStats, ...],
) -> tuple[SkillUsageStats, ...]:
    return tuple(
        sorted(skills, key=lambda item: (-item.usage_score, item.skill))
    )


def _sort_usage_by_search_priority(
    skills: tuple[SkillUsageStats, ...],
) -> tuple[SkillUsageStats, ...]:
    return tuple(
        sorted(
            skills,
            key=lambda item: (-item.search_priority, item.skill),
        )
    )


def _sort_usage_by_calls(
    skills: tuple[SkillUsageStats, ...],
) -> tuple[SkillUsageStats, ...]:
    return tuple(sorted(skills, key=lambda item: (-item.calls, item.skill)))


_USAGE_SORTERS: Mapping[
    str,
    Callable[[tuple[SkillUsageStats, ...]], tuple[SkillUsageStats, ...]],
] = {
    "name": _sort_usage_by_name,
    "search_bias": _sort_usage_by_search_bias,
    "usage_score": _sort_usage_by_usage_score,
    "search_priority": _sort_usage_by_search_priority,
    "calls": _sort_usage_by_calls,
}


def _order_usage_skills(
    skills: tuple[SkillUsageStats, ...], sort: str
) -> tuple[SkillUsageStats, ...]:
    return _USAGE_SORTERS.get(sort, _sort_usage_by_calls)(skills)


def _usage_summary_text(report: UsageReport) -> str:
    bias = "-" if report.search_bias is None else f"{report.search_bias:.3f}"
    return (
        f"skills_root={report.skills_root} calls={report.total_calls} "
        f"skills={report.distinct_skills} devices={len(report.devices)} "
        f"search_queries={report.search_queries} search_bias={bias}"
    )


def _usage_row_text(item: SkillUsageStats) -> str:
    share = "-" if item.search_bias is None else f"{item.search_bias:.3f}"
    last = item.last_used.isoformat() if item.last_used is not None else "-"
    devices = ",".join(item.devices) or "-"
    return (
        f"{item.calls}\t{item.direct_reads}\t"
        f"{item.search_assisted_reads}\t{share}\t{item.usage_score:.3f}\t"
        f"{item.search_hits}\t{item.search_top_hits}\t{last}\t"
        f"{devices}\t{item.skill}"
    )


def _print_usage_missing(report: UsageReport) -> None:
    print(f"\nnever used ({len(report.missing_skills)}):")
    for index in range(0, len(report.missing_skills), 6):
        print("  " + ", ".join(report.missing_skills[index : index + 6]))


def _print_usage_report(report: UsageReport, args: argparse.Namespace) -> None:
    if args.json:
        print(
            json.dumps(
                report.model_dump(mode="json"),
                indent=2,
                sort_keys=True,
                ensure_ascii=False,
            )
        )
        return
    print(_usage_summary_text(report))
    print("calls\tdirect\tsearch\tshare\tscore\thits\ttop\tlast\tdevices\tskill")
    for item in report.skills[: args.top]:
        print(_usage_row_text(item))
    if not report.skills:
        print("no usage events")
    if args.missing:
        _print_usage_missing(report)


def _agent_report_text(report: AgentSyncReport) -> str:
    lines = [
        f"skills_root={report.skills_root} database={report.database} "
        f"desired={len(report.desired)} "
        f"missing_sources={len(report.missing_sources)} "
        f"dry_run={report.dry_run}"
    ]
    for root in report.roots:
        lines.append(
            f"{root.name}\t{root.path}\texists={root.exists} "
            f"linked={len(root.linked)} missing={len(root.missing)} "
            f"stale={len(root.stale)} conflicts={len(root.conflicts)} "
            f"unmanaged={len(root.unmanaged)} "
            f"created={len(root.created)} replaced={len(root.replaced)} "
            f"removed={len(root.removed)} errors={len(root.errors)}"
        )
        for error in root.errors:
            lines.append(f"  error: {error}")
    return "\n".join(lines)


def _print_agent_report(report: AgentSyncReport, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(asdict(report), indent=2, sort_keys=True))
        return
    print(_agent_report_text(report))


def _agents_status(args: argparse.Namespace) -> int:
    root = _resolved_skills_root(args)
    report = plan_agent_roots(
        skills_root=root,
        database=args.database,
    )
    _print_agent_report(report, as_json=args.json)
    return 0


def _agent_sync_failed(report: AgentSyncReport) -> bool:
    if report.missing_sources:
        return True
    return any(root.errors or root.conflicts for root in report.roots)


def _agents_sync(args: argparse.Namespace) -> int:
    root = _resolved_skills_root(args)
    report = sync_agent_roots(
        skills_root=root,
        database=args.database,
        dry_run=args.dry_run,
    )
    _print_agent_report(report, as_json=args.json)
    return 1 if _agent_sync_failed(report) else 0


def _print_discovery(report: DiscoveryReport, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(asdict(report), indent=2, sort_keys=True))
        return
    print(
        f"skills_root={report.skills_root} database={report.database or '-'} "
        f"roots={','.join(report.roots) or '-'} "
        f"discovered={len(report.skills)} "
        f"counts={report.counts}"
    )
    for skill in report.skills:
        print(
            f"{skill.name}\t{skill.location}\t{skill.kind}\t"
            f"valid={skill.valid}\t{skill.management}\t{skill.path}"
        )
    if report.duplicate_names:
        print(f"duplicates={','.join(report.duplicate_names)}")


def _discover(args: argparse.Namespace) -> int:
    root = _resolved_skills_root(args)
    report = discover_skills(
        skills_root=root,
        database=args.database,
    )
    _print_discovery(report, as_json=args.json)
    return 0


def _print_audit(report: AuditReport, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(asdict(report), indent=2, sort_keys=True))
        return
    for finding in report.findings:
        print(
            f"{finding.severity}\t{finding.code}\t"
            f"{finding.asset or '-'}\t{finding.path or '-'}\t"
            f"{finding.message}"
        )
    print(
        f"status={report.status} errors={report.errors} "
        f"warnings={report.warnings} discovered={report.discovered} "
        f"managed={report.managed}"
    )


def _audit(args: argparse.Namespace) -> int:
    root = _resolved_skills_root(args)
    report = build_audit_report(
        skills_root=root,
        database=args.database,
        repo=args.repo,
        event_log=args.event_log,
    )
    _print_audit(report, as_json=args.json)
    if report.errors:
        return 1
    return 1 if args.strict and report.warnings else 0


def _print_visualization(result: VisualizationResult, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(asdict(result), indent=2, sort_keys=True))
        return
    print(
        f"dashboard: {result.output}\n"
        f"status={result.status} managed={result.managed} "
        f"released={result.released} reads={result.reads} "
        f"devices={result.devices} audit_errors={result.audit_errors} "
        f"audit_warnings={result.audit_warnings}"
    )


def _visualize(args: argparse.Namespace) -> int:
    result = write_dashboard(
        output=args.output,
        skills_root=_resolved_skills_root(args),
        database=args.database,
        repo=args.repo,
        event_log=args.event_log,
        shared_ledger=args.shared_ledger,
        output_format=args.format,
    )
    _print_visualization(result, as_json=args.json)
    return 0


def _retire(args: argparse.Namespace) -> int:
    with _open_service(args.repo, args.database) as service:
        record = service.retire_skill(
            args.name,
            superseded_by=args.superseded_by,
        )
    current = (
        record.release.current.version
        if record.release.current is not None
        else None
    )
    _emit_event(
        EventKind.SKILL_RETIRED,
        record.name,
        detail=f"retire {record.name}",
        data={
            "reviewer": args.reviewer,
            "reason": args.reason,
            "superseded_by": args.superseded_by,
            "version": current,
        },
        skills_root=_resolved_skills_root(args),
        event_log=args.event_log,
        shared_ledger=args.shared_ledger,
    )
    print(f"retired: {record.name}")
    return 0


def _usage_migrate(args: argparse.Namespace) -> int:
    root = _resolved_skills_root(args)
    result = migrate_legacy_usage(
        skills_root=root,
        event_log=args.event_log,
        shared_ledger=args.shared_ledger,
        dry_run=args.dry_run,
    )
    if args.json:
        print(
            json.dumps(
                result.model_dump(mode="json"),
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    print(
        f"legacy_reads={result.legacy_reads} "
        f"migrated={result.migrated_reads} "
        f"skipped={result.skipped_reads} "
        f"dry_run={result.dry_run} event_log={result.event_log}"
    )
    return 0


def _usage_report(args: argparse.Namespace) -> int:
    root = _resolved_skills_root(args)
    if args.top < 0:
        raise UsageError("--top must be non-negative")
    if args.search_window_seconds < 0:
        raise UsageError("--search-window-seconds must be non-negative")
    since = parse_since(args.since)
    report = build_usage_report(
        skills_root=root,
        event_log=args.event_log,
        shared_ledger=args.shared_ledger,
        since=since,
        local_only=args.local_only,
        backfill=args.backfill,
        search_window_seconds=args.search_window_seconds,
    )
    ordered = _order_usage_skills(report.skills, args.sort)
    report = report.model_copy(update={"skills": ordered})
    _print_usage_report(report, args)
    return 0


def _validate(args: argparse.Namespace) -> int:
    result = parse_skill_bundle(
        load_skill_directory(args.skill_dir),
        allow_extensions=args.allow_extensions,
    )
    if not result.report.is_valid:
        print(result.report.format(), file=sys.stderr)
        return 1
    skill = result.require_skill()
    print(f"valid: {skill.directory} ({skill.name})")
    return 0


def _build_import_approval(
    args: argparse.Namespace,
    *,
    asset_kind: AssetKind,
    asset_name: str,
) -> ApprovalDecision:
    return ApprovalDecision(
        asset_kind=asset_kind,
        asset_name=asset_name,
        version=args.version,
        replay=ValidationOutcome.PASSED,
        approval=ValidationOutcome.PASSED,
        reviewer=args.reviewer,
        decided_at=datetime.now(UTC),
        rationale=args.reason,
    )


def _skill_import_approval(
    args: argparse.Namespace, asset_name: str
) -> ApprovalDecision | None:
    if not args.approve:
        return None
    if not args.reviewer:
        raise SkillServiceError("--reviewer is required with --approve")
    return _build_import_approval(
        args, asset_kind=AssetKind.SKILL, asset_name=asset_name
    )


def _workflow_import_approval(
    args: argparse.Namespace, asset_name: str
) -> ApprovalDecision | None:
    if not args.approve:
        return None
    if not args.reviewer:
        raise WorkflowServiceError("--reviewer is required with --approve")
    return _build_import_approval(
        args, asset_kind=AssetKind.WORKFLOW, asset_name=asset_name
    )


def _prompt_import_approval(
    args: argparse.Namespace, asset_name: str
) -> ApprovalDecision | None:
    if not args.approve:
        return None
    if not args.reviewer:
        raise PromptServiceError("--reviewer is required with --approve")
    return _build_import_approval(
        args, asset_kind=AssetKind.PROMPT, asset_name=asset_name
    )


def _emit_import_events(
    args: argparse.Namespace,
    result: ImportResult | WorkflowImportResult | PromptImportResult,
    *,
    imported_event: EventKind,
    asset_kind: str,
    detail: str,
) -> None:
    _emit_event(
        imported_event,
        result.record.name,
        detail=detail,
        data={
            "asset_kind": asset_kind,
            "version": args.version,
            "status": result.status,
            "commit_sha": result.content_ref.commit_sha,
            "origin": result.candidate.origin.value,
        },
    )
    if result.promotion is None:
        return
    promotion_kind = (
        EventKind.CANDIDATE_PROMOTED
        if result.status == "promoted"
        else EventKind.CANDIDATE_REJECTED
    )
    _emit_event(
        promotion_kind,
        result.record.name,
        detail=f"{promotion_kind.value} {result.record.name}@{args.version}",
        data={
            "asset_kind": asset_kind,
            "version": args.version,
            "reviewer": args.reviewer,
        },
    )


def _print_import_outcome(
    result: ImportResult | WorkflowImportResult | PromptImportResult, version: str
) -> None:
    print(
        f"{result.status}: {result.record.name}@{version} "
        f"({result.content_ref.commit_sha[:12]})"
    )
    current = result.record.release.current
    if current is not None:
        print(f"current: {current.version}")


def _import(args: argparse.Namespace) -> int:
    files = load_skill_directory(args.skill_dir)
    parsed = parse_skill_bundle(
        files, allow_extensions=args.allow_extensions
    ).require_skill()
    approval = _skill_import_approval(args, parsed.name)
    with _open_service(args.repo, args.database) as service:
        result = service.import_skill(
            files,
            version=args.version,
            message=args.message,
            approval=approval,
            proposed_by=args.proposed_by,
            allow_extensions=args.allow_extensions,
        )
    _emit_import_events(
        args,
        result,
        imported_event=EventKind.SKILL_IMPORTED,
        asset_kind="skill",
        detail=f"import {result.record.name}@{args.version}",
    )
    _print_import_outcome(result, args.version)
    return 0


def _list_records(args: argparse.Namespace) -> tuple[SkillRecord, ...]:
    with _open_registry(args.database) as registry:
        records = registry.list_skills()
    if args.all:
        return records
    return tuple(
        record for record in records if record.status is RecordStatus.ACTIVE
    )


def _print_skill_record(record: SkillRecord) -> None:
    current = (
        record.release.current.version
        if record.release.current is not None
        else "-"
    )
    pending = ",".join(item.version for item in record.candidates) or "-"
    print(
        f"{record.name}\t{current}\tpending:{pending}\t"
        f"{record.status.value}\t{record.description}"
    )


def _print_skill_list(records: tuple[SkillRecord, ...], *, as_json: bool) -> None:
    if as_json:
        print(
            json.dumps(
                [record.model_dump(mode="json") for record in records],
                indent=2,
                sort_keys=True,
            )
        )
        return
    if not records:
        print("no skills registered")
        return
    for record in records:
        _print_skill_record(record)


def _list(args: argparse.Namespace) -> int:
    _print_skill_list(_list_records(args), as_json=args.json)
    return 0


def _show(args: argparse.Namespace) -> int:
    with _open_registry(args.database) as registry:
        record = registry.get_skill(args.name)
    if record is None:
        raise SkillNotFoundError(f"skill {args.name!r} is not registered")
    print(record.model_dump_json(indent=2))
    return 0


def _model_import(args: argparse.Namespace) -> int:
    profile = ModelProfile.model_validate_json(
        args.file.read_text(encoding="utf-8")
    )
    with _open_registry(args.database) as registry:
        registry.save_model_profile(profile)
    print(f"saved: {profile.model_id}")
    return 0


def _model_list(args: argparse.Namespace) -> int:
    with _open_registry(args.database) as registry:
        profiles = registry.list_model_profiles()
    if not profiles:
        print("no model profiles registered")
        return 0
    for profile in profiles:
        adapter = profile.adapter_key or "-"
        print(
            f"{profile.model_id}\t{profile.provider}\t{profile.display_name}\t"
            f"{profile.context_window}\t{profile.max_output_tokens}\t{adapter}"
        )
    return 0


def _model_show(args: argparse.Namespace) -> int:
    with _open_registry(args.database) as registry:
        profile = registry.get_model_profile(args.model_id)
    if profile is None:
        raise LifecycleError(f"model {args.model_id!r} is not registered")
    print(profile.model_dump_json(indent=2))
    return 0


def _model_delete(args: argparse.Namespace) -> int:
    with _open_registry(args.database) as registry:
        deleted = registry.delete_model_profile(args.model_id)
    if not deleted:
        raise LifecycleError(f"model {args.model_id!r} is not registered")
    print(f"deleted: {args.model_id}")
    return 0


def _files(args: argparse.Namespace) -> int:
    kind = AssetKind(args.kind)
    with _open_platform(args.repo, args.database) as (store, registry):
        record: SkillRecord | WorkflowRecord | PromptRecord | None
        if kind is AssetKind.SKILL:
            record = registry.get_skill(args.name)
        elif kind is AssetKind.WORKFLOW:
            record = registry.get_workflow(args.name)
        else:
            record = registry.get_prompt(args.name)
        if record is None:
            if kind is AssetKind.SKILL:
                raise SkillNotFoundError(f"skill {args.name!r} is not registered")
            if kind is AssetKind.WORKFLOW:
                raise LifecycleError(
                    f"workflow {args.name!r} is not registered"
                )
            raise PromptNotFoundError(f"prompt {args.name!r} is not registered")
        revision = record.release.current
        if args.version is not None:
            revision = next(
                (item for item in record.release.history if item.version == args.version),
                None,
            )
        if revision is None:
            raise LifecycleError(
                f"{kind.value} {args.name!r} has no released version"
                + ("" if args.version is None else f" {args.version!r}")
            )
        raw = store.read_revision(revision.content_ref)
    prefix = f"{kind.directory}/{args.name}/"
    output: dict[str, str] = {}
    for path, data in sorted(raw.items()):
        relative = path[len(prefix) :] if path.startswith(prefix) else path
        try:
            output[relative] = (
                data if isinstance(data, str) else data.decode("utf-8")
            )
        except UnicodeDecodeError as exc:
            raise LifecycleError(f"file {path!r} is not valid UTF-8") from exc
    print(
        json.dumps(
            {
                "name": args.name,
                "asset_kind": kind.value,
                "version": revision.version,
                "files": output,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def _diff(args: argparse.Namespace) -> int:
    if args.kind == "skill":
        kind = AssetKind.SKILL
    elif args.kind == "workflow":
        kind = AssetKind.WORKFLOW
    else:
        kind = AssetKind.PROMPT
    store = GitContentStore(args.repo)
    store.init()
    diffs = diff_versions(
        store,
        asset_kind=kind,
        asset_name=args.name,
        from_version=args.from_version,
        to_version=args.to_version,
    )
    print(
        f"diff: {kind.value}/{args.name} {args.from_version} -> "
        f"{args.to_version} ({len(diffs)} files changed)"
    )
    if not diffs:
        print("no differences")
        return 0
    for diff in diffs:
        print(
            render_diff(
                diff,
                from_label=args.from_version,
                to_label=args.to_version,
            )
        )
    return 0


def _rollback(args: argparse.Namespace) -> int:
    with _open_service(args.repo, args.database) as service:
        record = service.rollback_skill(
            args.name,
            args.to,
            reviewer=args.reviewer,
            reason=args.reason,
        )
    last_rollback = record.release.rollbacks[-1] if record.release.rollbacks else None
    _emit_event(
        EventKind.RELEASE_ROLLED_BACK,
        record.name,
        detail=f"rollback {record.name} to {args.to}",
        data={
            "asset_kind": "skill",
            "version": args.to,
            "from_version": None if last_rollback is None else last_rollback.from_version,
            "reviewer": args.reviewer,
        },
    )
    current = record.release.current
    current_version = current.version if current is not None else "-"
    print(
        f"rolled back: {record.name} -> {args.to} "
        f"(current {current_version}; rollbacks {len(record.release.rollbacks)})"
    )
    return 0


def _decision_verdict(args: argparse.Namespace) -> ValidationOutcome:
    if args.reject:
        return ValidationOutcome.FAILED
    return ValidationOutcome.PASSED


def _decision_outcome(
    record: SkillRecord | WorkflowRecord | PromptRecord,
    version: str,
) -> str:
    current = record.release.current
    if current is not None and current.version == version:
        return "promoted"
    return "rejected"


def _emit_decision_event(
    args: argparse.Namespace,
    record: SkillRecord | WorkflowRecord | PromptRecord,
    *,
    asset_kind: str,
) -> None:
    status = _decision_outcome(record, args.version)
    if status == "promoted":
        event_kind = EventKind.CANDIDATE_PROMOTED
    else:
        event_kind = EventKind.CANDIDATE_REJECTED
    _emit_event(
        event_kind,
        record.name,
        detail=f"{status}: {record.name}@{args.version}",
        data={
            "asset_kind": asset_kind,
            "version": args.version,
            "reviewer": args.reviewer,
        },
    )
    print(f"{status}: {record.name}@{args.version}")


def _approve(args: argparse.Namespace) -> int:
    verdict = _decision_verdict(args)
    with _open_service(args.repo, args.database) as service:
        record = service.decide_skill(
            args.name,
            args.version,
            reviewer=args.reviewer,
            approval=verdict,
            rationale=args.reason,
        )
    _emit_decision_event(args, record, asset_kind="skill")
    return 0


def _load_plan(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _require_deduplicate_approval(args: argparse.Namespace) -> None:
    if not args.approve or not args.reviewer:
        raise SkillServiceError(
            "deduplicate requires --approve and --reviewer"
        )


def _require_publish_approval(
    plan: MergePlan,
    args: argparse.Namespace,
) -> None:
    if not (
        args.result_dir
        and args.version
        and args.approve
        and args.reviewer
    ):
        raise SkillServiceError(
            f"{plan.operation.value} requires --result-dir, --version, "
            "--approve, and --reviewer"
        )


def _validate_merge_approval(plan: MergePlan, args: argparse.Namespace) -> None:
    if plan.operation is OperationKind.DEDUPLICATE:
        _require_deduplicate_approval(args)
        return
    _require_publish_approval(plan, args)


def _merge_decision(
    plan: MergePlan,
    args: argparse.Namespace,
) -> ApprovalDecision:
    return ApprovalDecision(
        asset_kind=AssetKind.SKILL,
        asset_name=plan.result_name,
        version=args.version,
        replay=ValidationOutcome.PASSED,
        approval=ValidationOutcome.PASSED,
        reviewer=args.reviewer,
        decided_at=datetime.now(UTC),
        rationale=args.reason,
    )


def _run_merge_with(
    merge: MergeService,
    plan: MergePlan,
    args: argparse.Namespace,
) -> MergeOutcome:
    _validate_merge_approval(plan, args)
    if plan.operation is OperationKind.DEDUPLICATE:
        return merge.merge(plan, reviewer=args.reviewer)
    decision = _merge_decision(plan, args)
    return merge.merge(
        plan,
        version=args.version,
        files=load_skill_directory(args.result_dir),
        decision=decision,
    )


def _emit_merge_completed(
    plan: MergePlan, outcome: MergeOutcome
) -> None:
    _emit_event(
        EventKind.MERGE_COMPLETED,
        plan.result_name,
        detail=f"{plan.operation.value} -> {plan.result_name}",
        data={
            "operation": plan.operation.value,
            "status": outcome.status,
            "retired": list(outcome.retired),
            "sources": list(plan.sources),
        },
    )


def _print_merge_outcome(plan: MergePlan, outcome: MergeOutcome) -> None:
    print(f"{outcome.status}: {plan.operation.value} -> {plan.result_name}")
    if outcome.retired:
        print(f"retired: {', '.join(outcome.retired)}")
    if outcome.record is not None and outcome.record.release.current is not None:
        print(f"current: {outcome.record.release.current.version}")


def _merge(args: argparse.Namespace) -> int:
    plan = MergePlan.model_validate_json(_load_plan(args.plan))
    with _open_merge(args.repo, args.database) as merge:
        outcome = _run_merge_with(merge, plan, args)
    _emit_merge_completed(plan, outcome)
    _print_merge_outcome(plan, outcome)
    return 0


def _pair_specs(specs: Sequence[str] | None) -> Sequence[str]:
    return specs or ()


def _parse_pair(spec: str, flag: str) -> tuple[str, str]:
    name, separator, value = spec.partition("=")
    if not separator or not name or not value:
        raise SkillServiceError(f"{flag} expects NAME=VALUE, got {spec!r}")
    return name, value


def _pairs(specs: Sequence[str] | None, flag: str) -> dict[str, str]:
    pairs: dict[str, str] = {}
    for spec in _pair_specs(specs):
        name, value = _parse_pair(spec, flag)
        if name in pairs:
            raise SkillServiceError(f"{flag} repeats {name!r}")
        pairs[name] = value
    return pairs


def _workflow_import(args: argparse.Namespace) -> int:
    files = load_workflow_path(args.workflow_path)
    parsed = parse_workflow_bundle(files)
    approval = _workflow_import_approval(args, parsed.name)
    with _open_workflow_service(args.repo, args.database) as service:
        result = service.import_workflow(
            files,
            version=args.version,
            message=args.message,
            approval=approval,
            proposed_by=args.proposed_by,
        )
    _emit_import_events(
        args,
        result,
        imported_event=EventKind.WORKFLOW_IMPORTED,
        asset_kind="workflow",
        detail=f"import workflow {result.record.name}@{args.version}",
    )
    _print_import_outcome(result, args.version)
    return 0


def _workflow_current_version(record: WorkflowRecord) -> str:
    current = record.release.current
    return "-" if current is None else current.version


def _workflow_pending_versions(record: WorkflowRecord) -> str:
    return ",".join(item.version for item in record.candidates) or "-"


def _print_workflow_record(record: WorkflowRecord) -> None:
    print(
        f"{record.name}\t{_workflow_current_version(record)}\t"
        f"pending:{_workflow_pending_versions(record)}\t{record.description}"
    )


def _print_workflow_records(records: Sequence[WorkflowRecord]) -> None:
    for record in records:
        _print_workflow_record(record)


def _workflow_list(args: argparse.Namespace) -> int:
    with _open_registry(args.database) as registry:
        records = registry.list_workflows()
    if not records:
        print("no workflows registered")
        return 0
    _print_workflow_records(records)
    return 0


def _workflow_show(args: argparse.Namespace) -> int:
    with _open_registry(args.database) as registry:
        record = registry.get_workflow(args.name)
    if record is None:
        raise WorkflowNotFoundError(f"workflow {args.name!r} is not registered")
    print(record.model_dump_json(indent=2))
    return 0


def _workflow_approve(args: argparse.Namespace) -> int:
    verdict = _decision_verdict(args)
    with _open_workflow_service(args.repo, args.database) as service:
        record = service.decide_workflow(
            args.name,
            args.version,
            reviewer=args.reviewer,
            approval=verdict,
            rationale=args.reason,
        )
    _emit_decision_event(args, record, asset_kind="workflow")
    return 0


def _workflow_rollback(args: argparse.Namespace) -> int:
    with _open_workflow_service(args.repo, args.database) as service:
        record = service.rollback_workflow(
            args.name,
            args.to,
            reviewer=args.reviewer,
            reason=args.reason,
        )
    last_rollback = record.release.rollbacks[-1] if record.release.rollbacks else None
    _emit_event(
        EventKind.RELEASE_ROLLED_BACK,
        record.name,
        detail=f"rollback workflow {record.name} to {args.to}",
        data={
            "asset_kind": "workflow",
            "version": args.to,
            "from_version": None if last_rollback is None else last_rollback.from_version,
            "reviewer": args.reviewer,
        },
    )
    current = record.release.current
    current_version = current.version if current is not None else "-"
    print(
        f"rolled back: {record.name} -> {args.to} "
        f"(current {current_version}; rollbacks {len(record.release.rollbacks)})"
    )
    return 0


def _prompt_import(args: argparse.Namespace) -> int:
    files = load_prompt_directory(args.prompt_dir)
    parsed = parse_prompt_bundle(files)
    approval = _prompt_import_approval(args, parsed.name)
    with _open_prompt_service(args.repo, args.database) as service:
        result = service.import_prompt(
            files,
            version=args.version,
            message=args.message,
            approval=approval,
            proposed_by=args.proposed_by,
        )
    _emit_import_events(
        args,
        result,
        imported_event=EventKind.PROMPT_IMPORTED,
        asset_kind="prompt",
        detail=f"import prompt {result.record.name}@{args.version}",
    )
    _print_import_outcome(result, args.version)
    return 0


def _prompt_list(args: argparse.Namespace) -> int:
    with _open_registry(args.database) as registry:
        records = registry.list_prompts()
    if not records:
        print("no prompts registered")
        return 0
    for record in records:
        current = record.release.current
        pending = ",".join(item.version for item in record.candidates) or "-"
        print(
            f"{record.name}\t"
            f"{'-' if current is None else current.version}\tpending:{pending}"
        )
    return 0


def _prompt_show(args: argparse.Namespace) -> int:
    with _open_registry(args.database) as registry:
        record = registry.get_prompt(args.name)
    if record is None:
        raise PromptNotFoundError(f"prompt {args.name!r} is not registered")
    print(record.model_dump_json(indent=2))
    return 0


def _prompt_approve(args: argparse.Namespace) -> int:
    verdict = _decision_verdict(args)
    with _open_prompt_service(args.repo, args.database) as service:
        record = service.decide_prompt(
            args.name,
            args.version,
            reviewer=args.reviewer,
            approval=verdict,
            rationale=args.reason,
        )
    _emit_decision_event(args, record, asset_kind="prompt")
    return 0


def _prompt_rollback(args: argparse.Namespace) -> int:
    with _open_prompt_service(args.repo, args.database) as service:
        record = service.rollback_prompt(
            args.name,
            args.to,
            reviewer=args.reviewer,
            reason=args.reason,
        )
    last_rollback = record.release.rollbacks[-1] if record.release.rollbacks else None
    _emit_event(
        EventKind.RELEASE_ROLLED_BACK,
        record.name,
        detail=f"rollback prompt {record.name} to {args.to}",
        data={
            "asset_kind": "prompt",
            "version": args.to,
            "from_version": None if last_rollback is None else last_rollback.from_version,
            "reviewer": args.reviewer,
        },
    )
    current = record.release.current
    current_version = current.version if current is not None else "-"
    print(
        f"rolled back: {record.name} -> {args.to} "
        f"(current {current_version}; rollbacks {len(record.release.rollbacks)})"
    )
    return 0


def _prompt_files(args: argparse.Namespace) -> int:
    with _open_prompt_service(args.repo, args.database) as service:
        version, files = service.read_prompt_files(args.name, args.version)
    print(
        json.dumps(
            {"name": args.name, "version": version, "files": files},
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def _materialize_skill_event(
    args: argparse.Namespace,
    skills_root: Path,
    record: SkillRecord,
) -> None:
    current = record.release.current
    if current is None:
        return
    _emit_event(
        EventKind.SKILL_CHANGED,
        record.name,
        detail=(
            f"materialized {record.name}@{current.version} "
            "from released content"
        ),
        data={
            "status": "valid",
            "path": str(skills_root / record.name),
            "version": current.version,
        },
        skills_root=skills_root,
        event_log=args.event_log,
        shared_ledger=args.shared_ledger,
    )


def _materialize(args: argparse.Namespace) -> int:
    skills_root = _resolved_skills_root(args)
    from skill_registry.automation import materialize_skill_release

    materialized: list[str] = []
    unchanged: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []
    with _open_platform(args.repo, args.database) as (store, registry):
        records = registry.list_skills()
        if args.name is not None:
            records = tuple(item for item in records if item.name == args.name)
            if not records:
                raise SkillNotFoundError(f"skill {args.name!r} is not registered")
        for record in records:
            if record.status is not RecordStatus.ACTIVE or record.release.current is None:
                skipped.append(record.name)
                continue
            try:
                changed = materialize_skill_release(store, record, skills_root)
            except (LifecycleError, OSError) as exc:
                errors.append(f"materialize {record.name}: {exc}")
                continue
            if not changed:
                unchanged.append(record.name)
                continue
            materialized.append(record.name)
            _materialize_skill_event(args, skills_root, record)
    payload = {
        "skills_root": str(skills_root),
        "materialized": materialized,
        "unchanged": unchanged,
        "skipped": skipped,
        "errors": errors,
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(
            f"materialized={len(materialized)} unchanged={len(unchanged)} "
            f"skipped={len(skipped)} errors={len(errors)}"
        )
        for error in errors:
            print(f"materialize error: {error}", file=sys.stderr)
    return 1 if errors else 0


def _load_json_object(path: Path, label: str) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise OptimizationError(f"{label} file {path} is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise OptimizationError(f"{label} file {path} must contain a JSON object")
    return cast(dict[str, Any], payload)


def _optimize_target_model(args: argparse.Namespace) -> ModelProfile | None:
    if args.target_model is None:
        return None
    return ModelProfile.model_validate_json(
        args.target_model.read_text(encoding="utf-8")
    )


def _optimize_task_set(args: argparse.Namespace) -> TaskSet | None:
    if args.task_set is None:
        return None
    return load_task_set(args.task_set)


def _optimize_feedback(args: argparse.Namespace) -> dict[str, Any]:
    if args.feedback is None:
        return {}
    return _load_json_object(args.feedback, "feedback")


def _optimize_usage_stats(args: argparse.Namespace) -> SkillUsageStats | None:
    if args.kind != "skill" or args.no_usage:
        return None
    usage_report = build_usage_report(
        skills_root=args.skills_root,
        event_log=args.event_log,
        shared_ledger=args.shared_ledger,
    )
    return next(
        (item for item in usage_report.skills if item.skill == args.name),
        None,
    )


def _run_optimization(
    args: argparse.Namespace,
    *,
    optimizer: SubprocessOptimizer,
    target_model: ModelProfile | None,
    task_set: TaskSet | None,
    feedback: dict[str, Any],
    metadata: Mapping[str, str],
    usage_stats: SkillUsageStats | None,
) -> SkillOptimizationOutcome | WorkflowOptimizationOutcome:
    with _open_optimization(args.repo, args.database) as service:
        if args.kind == "skill":
            return service.optimize_skill(
                args.name,
                optimizer,
                version=args.version,
                target_model=target_model,
                task_set=task_set,
                usage=usage_stats,
                feedback=feedback,
                metadata=metadata,
            )
        return service.optimize_workflow(
            args.name,
            optimizer,
            version=args.version,
            target_model=target_model,
            task_set=task_set,
            feedback=feedback,
            metadata=metadata,
        )


def _emit_optimizer_proposed(
    args: argparse.Namespace,
    outcome: SkillOptimizationOutcome | WorkflowOptimizationOutcome,
) -> None:
    proposal = outcome.proposal
    result = outcome.import_result
    _emit_event(
        EventKind.OPTIMIZER_PROPOSED,
        result.record.name,
        detail=(
            f"optimizer {proposal.optimizer_id} proposed "
            f"{result.record.name}@{result.candidate.version}"
        ),
        data={
            "asset_kind": args.kind,
            "version": result.candidate.version,
            "base_version": proposal.base_version,
            "optimizer_id": proposal.optimizer_id,
            "status": result.status,
        },
        shared_ledger=args.shared_ledger,
    )


def _write_optimizer_output(
    args: argparse.Namespace,
    outcome: SkillOptimizationOutcome | WorkflowOptimizationOutcome,
) -> None:
    proposal = outcome.proposal
    result = outcome.import_result
    if args.output is not None:
        args.output.write_text(
            proposal.model_dump_json(indent=2), encoding="utf-8"
        )
    print(
        f"{result.status}: {result.record.name}@{result.candidate.version} "
        f"({result.content_ref.commit_sha[:12]})"
    )
    print(f"optimizer: {proposal.optimizer_id}")
    current = result.record.release.current
    if current is not None:
        print(f"current: {current.version}")
    if args.output is not None:
        print(f"written: {args.output}")


def _optimize(args: argparse.Namespace) -> int:
    optimizer = SubprocessOptimizer(
        shlex.split(args.optimizer_command),
        optimizer_id=args.optimizer_id,
        timeout_seconds=args.timeout,
        working_directory=args.optimizer_cwd,
    )
    outcome = _run_optimization(
        args,
        optimizer=optimizer,
        target_model=_optimize_target_model(args),
        task_set=_optimize_task_set(args),
        feedback=_optimize_feedback(args),
        metadata=_pairs(args.metadata, "--metadata"),
        usage_stats=_optimize_usage_stats(args),
    )
    _emit_optimizer_proposed(args, outcome)
    _write_optimizer_output(args, outcome)
    return 0


def _load_split_bundles(
    result_dirs: Mapping[str, str],
) -> dict[str, dict[str, str | bytes]]:
    return {
        name: load_skill_directory(Path(directory))
        for name, directory in result_dirs.items()
    }


def _split_decisions(
    plan: SplitPlan,
    versions: Mapping[str, str],
    args: argparse.Namespace,
) -> dict[str, ApprovalDecision] | None:
    if not args.approve:
        return None
    if not args.reviewer:
        raise SkillServiceError("--approve requires --reviewer")
    return {
        name: ApprovalDecision(
            asset_kind=AssetKind.SKILL,
            asset_name=name,
            version=versions[name],
            replay=ValidationOutcome.PASSED,
            approval=ValidationOutcome.PASSED,
            reviewer=args.reviewer,
            decided_at=datetime.now(UTC),
            rationale=args.reason,
        )
        for name in plan.results
        if name in versions
    }


def _emit_split_completed(plan: SplitPlan, outcome: SplitOutcome) -> None:
    _emit_event(
        EventKind.SPLIT_COMPLETED,
        plan.source,
        detail=f"split {plan.source} -> {', '.join(plan.results)}",
        data={
            "source": plan.source,
            "results": list(plan.results),
            "statuses": {
                name: result.status
                for name, result in outcome.results.items()
            },
        },
    )


def _print_split_outcome(
    outcome: SplitOutcome, versions: Mapping[str, str]
) -> None:
    for name, result in outcome.results.items():
        print(f"{result.status}: {name}@{versions[name]}")


def _split(args: argparse.Namespace) -> int:
    plan = SplitPlan.model_validate_json(_load_plan(args.plan))
    result_dirs = _pairs(args.result, "--result")
    versions = _pairs(args.version, "--version")
    bundles = _load_split_bundles(result_dirs)
    decisions = _split_decisions(plan, versions, args)
    with _open_merge(args.repo, args.database) as merge:
        outcome = merge.split(
            plan, bundles=bundles, versions=versions, decisions=decisions
        )
    _emit_split_completed(plan, outcome)
    _print_split_outcome(outcome, versions)
    return 0


def _evaluation_workflow(
    args: argparse.Namespace,
) -> WorkflowDefinition | None:
    if args.workflow is None:
        return None
    return WorkflowDefinition.model_validate_json(
        args.workflow.read_text(encoding="utf-8")
    )


def _evaluation_run_id(args: argparse.Namespace) -> str | None:
    run_id: str | None = args.run_id
    if args.records_dir is not None:
        if run_id is None:
            run_id = (
                datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
                + "-"
                + uuid.uuid4().hex[:8]
            )
        try:
            validate_run_id(run_id)
        except ValueError as exc:
            raise ExecutionError(str(exc)) from exc
    return run_id


def _evaluation_plan(
    args: argparse.Namespace,
    *,
    skill: ParsedSkill,
    old_model: ModelProfile,
    new_model: ModelProfile,
    workflow: WorkflowDefinition | None,
    run_id: str | None,
) -> UpgradePlan:
    return UpgradePlan(
        old_model=old_model,
        new_model=new_model,
        legacy_instructions=(
            skill.document.body
            if args.legacy_file is None
            else args.legacy_file.read_text(encoding="utf-8")
        ),
        skill=build_skill_definition(skill),
        skill_version=args.version,
        task_set=load_task_set(args.task_set, evaluator_id=args.evaluator),
        artifact_prefix=args.artifact_prefix,
        workflow=workflow,
        workflow_version=args.workflow_version,
        policy=AdapterPolicy(args.adapter_policy),
        workdir=args.harness_cwd,
        run_id=run_id,
    )


def _print_evaluation_table(comparison: UpgradeComparison) -> None:
    print(
        "config\tquality\tsuccess\tcost_usd\tp95_ms\ttool_calls\t"
        "human\tsafety\tlift"
    )
    undefined = frozenset({RunConfig.OLD_MODEL_OLD_SKILL, RunConfig.NEW_NO_SKILL})
    for run in comparison.runs:
        metrics = run.metrics
        lift = (
            "-"
            if run.config in undefined
            else f"{comparison.skill_lift(run.config):+.3f}"
        )
        print(
            f"{run.config.value}\t{metrics.quality:.3f}\t"
            f"{metrics.success_rate:.3f}\t{metrics.cost_usd:.3f}\t"
            f"{metrics.latency_p95_ms}\t{metrics.tool_calls}\t"
            f"{metrics.human_interventions}\t{metrics.safety_violations}\t{lift}"
        )


def _write_evaluation_payload(
    args: argparse.Namespace,
    result: UpgradeResult,
    comparison: UpgradeComparison,
) -> None:
    if args.output is None:
        return
    payload = {
        "comparison": comparison.model_dump(mode="json"),
        "traces": {
            config.value: list(refs)
            for config, refs in result.traces.items()
        },
    }
    args.output.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"written: {args.output}")


def _write_evaluation_records(
    args: argparse.Namespace,
    result: UpgradeResult,
    run_id: str | None,
    *,
    skill_name: str,
    harness_id: str,
) -> None:
    if args.records_dir is None or run_id is None:
        return
    metadata = {
        "skill_name": skill_name,
        "harness_id": harness_id,
    }
    if args.trace_dir is not None:
        metadata["trace_dir"] = str(args.trace_dir.expanduser().resolve())
    run_dir = write_case_records(
        result.case_records,
        args.records_dir,
        run_id=run_id,
        metadata=metadata,
    )
    print(f"records written: {run_dir}")


def _print_evaluation_traces(
    result: UpgradeResult,
    trace_store: DirectoryTraceStore | None,
) -> None:
    if trace_store is None:
        return
    written = sum(len(refs) for refs in result.persisted_traces.values())
    print(f"trace payloads written: {trace_store.root} ({written})")


def _emit_evaluation_completed(
    args: argparse.Namespace,
    comparison: UpgradeComparison,
    skill_name: str,
    run_id: str | None,
) -> None:
    _emit_event(
        EventKind.EVALUATION_COMPLETED,
        skill_name,
        detail=(
            f"evaluated {skill_name}@{args.version} "
            f"{comparison.old_model_id}->{comparison.new_model_id}"
        ),
        data={
            "skill_version": args.version,
            "old_model_id": comparison.old_model_id,
            "new_model_id": comparison.new_model_id,
            "workflow_version": args.workflow_version,
            "artifact_prefix": args.artifact_prefix,
            "run_id": run_id,
            "records_dir": None
            if args.records_dir is None
            else str(args.records_dir),
            "trace_dir": None if args.trace_dir is None else str(args.trace_dir),
        },
    )


def _write_evaluation_outputs(
    args: argparse.Namespace,
    *,
    result: UpgradeResult,
    comparison: UpgradeComparison,
    skill_name: str,
    harness_id: str,
    run_id: str | None,
    trace_store: DirectoryTraceStore | None,
) -> None:
    _write_evaluation_payload(args, result, comparison)
    _write_evaluation_records(
        args,
        result,
        run_id,
        skill_name=skill_name,
        harness_id=harness_id,
    )
    _print_evaluation_traces(result, trace_store)
    _emit_evaluation_completed(args, comparison, skill_name, run_id)


def _evaluation_harness(
    args: argparse.Namespace,
) -> SubprocessHarness | AcpHarness:
    if args.harness_protocol == "json":
        if (
            args.grader_command is not None
            or args.grader_timeout is not None
            or args.acp_permission_policy is not None
        ):
            raise ExecutionError(
                "--grader-command, --grader-timeout, and "
                "--acp-permission-policy require --harness-protocol acp"
            )
        return SubprocessHarness(
            shlex.split(args.harness_command),
            harness_id=args.harness_id,
            timeout_seconds=args.timeout,
            working_directory=args.harness_cwd,
        )
    if args.grader_command is None:
        raise ExecutionError(
            "--harness-protocol acp requires --grader-command"
        )
    grader_timeout = (
        120.0 if args.grader_timeout is None else args.grader_timeout
    )
    if grader_timeout <= 0:
        raise ExecutionError("--grader-timeout must be positive")
    try:
        agent_command = shlex.split(args.harness_command)
    except ValueError as exc:
        raise ExecutionError(f"invalid command: {exc}") from exc
    if not agent_command or not all(part.strip() for part in agent_command):
        raise ExecutionError("invalid command: empty harness command")
    raw_commands = args.grader_command
    commands = [raw_commands] if isinstance(raw_commands, str) else raw_commands
    graders: list[Grader] = []
    for raw_command in commands:
        try:
            grader_command = shlex.split(raw_command)
        except ValueError as exc:
            raise ExecutionError(f"invalid command: {exc}") from exc
        if not grader_command or not all(
            part.strip() for part in grader_command
        ):
            raise ExecutionError("invalid command: empty grader command")
        graders.append(
            Grader(
                grader_command,
                timeout_seconds=grader_timeout,
                working_directory=args.harness_cwd,
            )
        )
    grader: Grader | MultiGrader = (
        graders[0] if len(graders) == 1 else MultiGrader(graders)
    )
    return AcpHarness(
        agent_command,
        harness_id=args.harness_id,
        timeout_seconds=args.timeout,
        working_directory=args.harness_cwd,
        grader=grader,
        permission_policy=PermissionPolicy(
            args.acp_permission_policy or "deny"
        ),
    )


def _evaluate(args: argparse.Namespace) -> int:
    skill = parse_skill_bundle(
        load_skill_directory(args.skill_dir)
    ).require_skill()
    old_model = ModelProfile.model_validate_json(
        args.old_model.read_text(encoding="utf-8")
    )
    new_model = ModelProfile.model_validate_json(
        args.new_model.read_text(encoding="utf-8")
    )
    workflow = _evaluation_workflow(args)
    harness = _evaluation_harness(args)
    trace_store = (
        None if args.trace_dir is None else DirectoryTraceStore(args.trace_dir)
    )
    run_id = _evaluation_run_id(args)
    plan = _evaluation_plan(
        args,
        skill=skill,
        old_model=old_model,
        new_model=new_model,
        workflow=workflow,
        run_id=run_id,
    )
    result = UpgradeRunner(harness, trace_store=trace_store).run(plan)
    comparison = result.comparison
    _print_evaluation_table(comparison)
    _write_evaluation_outputs(
        args,
        result=result,
        comparison=comparison,
        skill_name=skill.name,
        harness_id=harness.harness_id,
        run_id=run_id,
        trace_store=trace_store,
    )
    return 0


def _ingest_quality_gate(
    args: argparse.Namespace, result: IngestResult
) -> int:
    if not (args.fail_on_new_quarantine and result.new_anomaly_records):
        return 0
    print(
        f"quality gate: {result.new_anomaly_records} new quarantine/"
        "conflict records",
        file=sys.stderr,
    )
    return 2


def _print_ingest_text(result: IngestResult) -> None:
    cases = result.case_records
    summaries = result.summary_runs
    print(f"batch: {result.batch_id}")
    print(
        "case records: "
        f"total={cases.total} accepted={cases.accepted} "
        f"quarantined={cases.quarantined} conflicts={cases.conflicts} "
        f"skipped={cases.skipped}"
    )
    print(
        "conservation: "
        f"{cases.accepted}+{cases.quarantined}+{cases.conflicts}+"
        f"{cases.skipped}={cases.total} "
        f"({'ok' if cases.conserved else 'FAILED'})"
    )
    print(
        "summary runs: "
        f"total={summaries.total} accepted={summaries.accepted} "
        f"quarantined={summaries.quarantined} conflicts={summaries.conflicts} "
        f"skipped={summaries.skipped}"
    )
    print(
        f"files: scanned={result.files_scanned} "
        f"skipped_unchanged={result.files_skipped} "
        f"current_group_issues={result.group_issues}"
    )


def _ingest_input_dir(args: argparse.Namespace) -> str | Path:
    input_dir = args.input_dir_option or args.input_dir
    if input_dir is None:
        raise AnalyticsError("ingest requires an input directory")
    return cast(str | Path, input_dir)


def _ingest(args: argparse.Namespace) -> int:
    if getattr(args, "dry_run", False):
        return _migration_dry_run(args.database)
    input_dir = _ingest_input_dir(args)
    with AnalysisStore(args.database) as store:
        result = ingest_directory(
            input_dir, store, batch_id=args.batch_id
        )
    if args.json:
        print(json.dumps(result.as_dict(), indent=2, sort_keys=True))
        return _ingest_quality_gate(args, result)
    _print_ingest_text(result)
    return _ingest_quality_gate(args, result)


def _migration_dry_run(database: Path | str, *, as_json: bool = False) -> int:
    plan = plan_migration(database)
    if as_json:
        print(json.dumps(plan, indent=2, sort_keys=True))
        return 0
    print(f"database: {plan['database']}")
    print(
        f"current: {plan['current_label']} "
        f"(version {plan['current_version']})"
    )
    print(f"target_version: {plan['target_version']}")
    print(f"backup_required: {str(plan['backup_required']).lower()}")
    changes = plan["changes"]
    if isinstance(changes, list) and changes:
        print("changes:")
        for change in changes:
            print(f" - {change}")
    else:
        print("changes: none")
    print("dry-run: no schema changes written")
    return 0


def _migrate(args: argparse.Namespace) -> int:
    database = args.database
    if args.dry_run:
        return _migration_dry_run(database, as_json=args.json)
    with AnalysisStore(database) as store:
        version = store.schema_version
        backup = store.last_backup_path
    print(f"analysis schema version: {version}")
    print(f"backup: {backup if backup is not None else 'not required'}")
    return 0


def _require_quarantine_database(database: Path | str) -> None:
    if not Path(database).exists():
        raise AnalyticsError(f"analysis database {database} does not exist")


def _validate_quarantine_limit(limit: int) -> None:
    if limit < 0:
        raise AnalyticsError("--limit must be non-negative")


def _quarantine_reason_codes(
    args: argparse.Namespace,
) -> tuple[str, ...] | None:
    if args.reason_codes:
        return tuple(args.reason_codes)
    return None


def _quarantine_rows(
    args: argparse.Namespace,
) -> tuple[QuarantineRow, ...]:
    database = (
        args.database_option or args.database_path or _DEFAULT_ANALYSIS_DATABASE
    )
    _require_quarantine_database(database)
    _validate_quarantine_limit(args.limit)
    with AnalysisStore(database) as store:
        return store.query_quarantine(
            reason_codes=_quarantine_reason_codes(args),
            source_file=args.source_file,
        )


def _print_quarantine_json(
    args: argparse.Namespace,
    rows: tuple[QuarantineRow, ...],
    samples: tuple[QuarantineRow, ...],
) -> None:
    filters = {
        "reason_codes": args.reason_codes or [],
        "source_file": args.source_file,
    }
    print(
        json.dumps(
            {
                "matching_rows": len(rows),
                "returned_samples": len(samples),
                "filters": filters,
                "samples": [asdict(row) for row in samples],
            },
            indent=2,
            sort_keys=True,
        )
    )


def _quarantine_reason_filter_label(args: argparse.Namespace) -> str:
    return ",".join(args.reason_codes or []) or "*"


def _quarantine_source_filter_label(args: argparse.Namespace) -> str:
    return args.source_file or "*"


def _print_quarantine_sample_rows(
    samples: tuple[QuarantineRow, ...],
) -> None:
    for row in samples:
        print(
            f"{row.source_path}:{row.line_number}\t{row.category}\t"
            f"{row.reason_code}\t{row.detail}"
        )


def _print_quarantine_text(
    args: argparse.Namespace,
    rows: tuple[QuarantineRow, ...],
    samples: tuple[QuarantineRow, ...],
) -> None:
    print(
        f"matching_rows={len(rows)} returned_samples={len(samples)} "
        f"reason_codes={_quarantine_reason_filter_label(args)} "
        f"source_file={_quarantine_source_filter_label(args)}"
    )
    _print_quarantine_sample_rows(samples)
    if not rows:
        print("no matching quarantine rows")


def _quarantine_list(args: argparse.Namespace) -> int:
    rows = _quarantine_rows(args)
    samples = rows[: args.limit]
    if args.json:
        _print_quarantine_json(args, rows, samples)
        return 0
    _print_quarantine_text(args, rows, samples)
    return 0


def _report(args: argparse.Namespace) -> int:
    return _run_report(args)


def _compare(args: argparse.Namespace) -> int:
    return _run_report(args)


def _validate_report_arguments(
    database: Path | str, args: argparse.Namespace
) -> None:
    if str(database) != ":memory:" and not Path(database).exists():
        raise AnalyticsError(f"analysis database {database} does not exist")
    if args.bootstrap_samples <= 0:
        raise AnalyticsError("--bootstrap must be a positive integer")
    if args.cost_threshold_pct < 0:
        raise AnalyticsError("--cost-threshold-pct must be non-negative")


def _write_analysis_report(
    database: Path | str, args: argparse.Namespace
) -> ReportOutcome:
    with AnalysisStore(database) as store:
        analysis = build_analysis(
            store,
            bootstrap_samples=args.bootstrap_samples,
            seed=args.seed,
            cost_threshold_pct=args.cost_threshold_pct,
            sensitivity_samples=args.sensitivity_samples,
        )
        return write_report(
            analysis,
            args.output_dir,
            seed=args.seed,
            bootstrap_samples=args.bootstrap_samples,
            cost_threshold_pct=args.cost_threshold_pct,
            generated_at=args.generated_at,
        )


def _print_report_outcome(
    args: argparse.Namespace, outcome: ReportOutcome
) -> None:
    print(f"report written: {outcome.output_dir / 'report.md'}")
    print(
        f"groups={outcome.groups} lift_rows={outcome.lift_rows} "
        f"comparisons={outcome.comparisons} mismatches={outcome.mismatches} "
        f"model_comparisons={outcome.model_comparisons} "
        f"quarantine_rows={outcome.quarantine_rows} "
        f"seed={args.seed} bootstrap={args.bootstrap_samples}"
    )


def _strict_quality_status(
    args: argparse.Namespace, outcome: ReportOutcome
) -> int:
    if not (args.strict_quality and outcome.mismatches):
        return 0
    print(
        f"strict quality check failed: {outcome.mismatches} summary mismatches",
        file=sys.stderr,
    )
    return 1


def _run_report(args: argparse.Namespace) -> int:
    database = args.database_option or args.database_path or _DEFAULT_ANALYSIS_DATABASE
    if getattr(args, "dry_run", False):
        return _migration_dry_run(database)
    _validate_report_arguments(database, args)
    outcome = _write_analysis_report(database, args)
    _print_report_outcome(args, outcome)
    return _strict_quality_status(args, outcome)


def _add_events_ledger_arguments(
    parser: argparse.ArgumentParser, *, shared: bool = True
) -> None:
    parser.add_argument(
        "--skills-root",
        type=Path,
        help="default: $SKILL_REGISTRY_SKILLS_ROOT or ~/.agents/skills",
    )
    parser.add_argument("--event-log", type=Path)
    if shared:
        parser.add_argument(
            "--shared-ledger",
            type=Path,
            help=(
                "shared ledger directory of per-device JSONL shards "
                "(default: $SKILL_REGISTRY_SHARED_LEDGER)"
            ),
        )


def _add_repo_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repo", type=Path, default=_DEFAULT_REPO)


def _add_database_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--database", type=Path, default=_DEFAULT_DATABASE)


def _add_repo_database_arguments(parser: argparse.ArgumentParser) -> None:
    _add_repo_argument(parser)
    _add_database_argument(parser)


def _add_report_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("database_path", type=Path, nargs="?")
    parser.add_argument(
        "--database",
        "--db",
        "--db-path",
        "--database-path",
        "--input-db",
        dest="database_option",
        type=Path,
    )
    parser.add_argument(
        "--output-dir",
        "--out-dir",
        "--out",
        "--output",
        dest="output_dir",
        type=Path,
        default=_DEFAULT_REPORT_DIR,
    )
    parser.add_argument(
        "--bootstrap",
        "--bootstrap-samples",
        "--iterations",
        dest="bootstrap_samples",
        type=int,
        default=10_000,
    )
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument(
        "--sensitivity-bootstrap",
        dest="sensitivity_samples",
        type=int,
        help=(
            "bootstrap replicates per omitted task set for sensitivity "
            "(default: min(1000, --bootstrap))"
        ),
    )
    parser.add_argument(
        "--cost-threshold-pct",
        "--max-cost-increase-pct",
        dest="cost_threshold_pct",
        type=float,
        default=25.0,
        help="acceptable increase in cost per successful task (default: 25)",
    )
    parser.add_argument(
        "--strict-quality",
        action="store_true",
        help="return exit code 1 when any summary metric mismatch is found",
    )
    parser.add_argument(
        "--generated-at",
        help="fixed ISO timestamp for manifest reproducibility testing",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print pending schema migration changes without writing or reporting",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="skill-registry",
        description="Manage versioned Agent Skills and Workflows.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate = subparsers.add_parser("validate", help="validate a skill directory")
    validate.add_argument("skill_dir", type=Path)
    validate.add_argument(
        "--allow-extensions",
        action="store_true",
        help="allow installed-pack frontmatter extensions and non-string metadata",
    )
    validate.set_defaults(handler=_validate)

    import_parser = subparsers.add_parser("import", help="import a skill revision")
    import_parser.add_argument("skill_dir", type=Path)
    import_parser.add_argument("--version", required=True)
    _add_repo_database_arguments(import_parser)
    import_parser.add_argument("--message")
    import_parser.add_argument("--proposed-by", default="human")
    import_parser.add_argument("--approve", action="store_true")
    import_parser.add_argument("--reviewer")
    import_parser.add_argument("--reason")
    import_parser.add_argument(
        "--allow-extensions",
        action="store_true",
        help="allow installed-pack frontmatter extensions and non-string metadata",
    )
    import_parser.set_defaults(handler=_import)

    list_parser = subparsers.add_parser("list", help="list registered skills")
    _add_database_argument(list_parser)
    list_parser.add_argument(
        "--all", action="store_true", help="include retired skills"
    )
    list_parser.add_argument(
        "--json", action="store_true", help="print full records as a JSON array"
    )
    list_parser.set_defaults(handler=_list)

    retire_parser = subparsers.add_parser(
        "retire",
        help="retire a skill while preserving its release history",
    )
    retire_parser.add_argument("name")
    retire_parser.add_argument("--reviewer", required=True)
    retire_parser.add_argument("--reason")
    retire_parser.add_argument("--superseded-by")
    _add_repo_database_arguments(retire_parser)
    _add_events_ledger_arguments(retire_parser)
    retire_parser.set_defaults(handler=_retire)

    merge_parser = subparsers.add_parser(
        "merge", help="execute a deduplicate/consolidate/compose plan"
    )
    merge_parser.add_argument("--plan", type=Path, required=True)
    merge_parser.add_argument("--result-dir", type=Path)
    merge_parser.add_argument("--version")
    merge_parser.add_argument("--approve", action="store_true")
    merge_parser.add_argument("--reviewer")
    merge_parser.add_argument("--reason")
    _add_repo_database_arguments(merge_parser)
    merge_parser.set_defaults(handler=_merge)

    split_parser = subparsers.add_parser(
        "split", help="publish one skill per split result"
    )
    split_parser.add_argument("--plan", type=Path, required=True)
    split_parser.add_argument(
        "--result", action="append", metavar="NAME=DIR", required=True
    )
    split_parser.add_argument("--version", action="append", metavar="NAME=VERSION")
    split_parser.add_argument("--approve", action="store_true")
    split_parser.add_argument("--reviewer")
    split_parser.add_argument("--reason")
    _add_repo_database_arguments(split_parser)
    split_parser.set_defaults(handler=_split)

    workflow_parser = subparsers.add_parser(
        "workflow", help="manage versioned workflow assets"
    )
    workflow_sub = workflow_parser.add_subparsers(
        dest="workflow_command", required=True
    )
    workflow_import = workflow_sub.add_parser(
        "import", help="import a workflow revision"
    )
    workflow_import.add_argument("workflow_path", type=Path)
    workflow_import.add_argument("--version", required=True)
    _add_repo_database_arguments(workflow_import)
    workflow_import.add_argument("--message")
    workflow_import.add_argument("--proposed-by", default="human")
    workflow_import.add_argument("--approve", action="store_true")
    workflow_import.add_argument("--reviewer")
    workflow_import.add_argument("--reason")
    workflow_import.set_defaults(handler=_workflow_import)

    workflow_list = workflow_sub.add_parser(
        "list", help="list registered workflows"
    )
    _add_database_argument(workflow_list)
    workflow_list.set_defaults(handler=_workflow_list)

    workflow_show = workflow_sub.add_parser(
        "show", help="print one workflow record as JSON"
    )
    workflow_show.add_argument("name")
    _add_database_argument(workflow_show)
    workflow_show.set_defaults(handler=_workflow_show)

    workflow_approve = workflow_sub.add_parser(
        "approve", help="decide a pending workflow candidate"
    )
    workflow_approve.add_argument("name")
    workflow_approve.add_argument("version")
    workflow_approve.add_argument("--reviewer", required=True)
    workflow_approve.add_argument("--reject", action="store_true")
    workflow_approve.add_argument("--reason")
    _add_repo_database_arguments(workflow_approve)
    workflow_approve.set_defaults(handler=_workflow_approve)

    workflow_rollback = workflow_sub.add_parser(
        "rollback", help="move the workflow release pointer to an older version"
    )
    workflow_rollback.add_argument("name")
    workflow_rollback.add_argument("--to", required=True)
    workflow_rollback.add_argument("--reviewer", required=True)
    workflow_rollback.add_argument("--reason")
    _add_repo_database_arguments(workflow_rollback)
    workflow_rollback.set_defaults(handler=_workflow_rollback)

    prompt_parser = subparsers.add_parser(
        "prompt", help="manage versioned prompt assets"
    )
    prompt_sub = prompt_parser.add_subparsers(
        dest="prompt_command", required=True
    )
    prompt_import = prompt_sub.add_parser(
        "import", help="import a prompt revision"
    )
    prompt_import.add_argument("prompt_dir", type=Path)
    prompt_import.add_argument("--version", required=True)
    _add_repo_database_arguments(prompt_import)
    prompt_import.add_argument("--message")
    prompt_import.add_argument("--proposed-by", default="human")
    prompt_import.add_argument("--approve", action="store_true")
    prompt_import.add_argument("--reviewer")
    prompt_import.add_argument("--reason")
    prompt_import.set_defaults(handler=_prompt_import)

    prompt_list = prompt_sub.add_parser(
        "list", help="list registered prompts"
    )
    _add_database_argument(prompt_list)
    prompt_list.set_defaults(handler=_prompt_list)

    prompt_show = prompt_sub.add_parser(
        "show", help="print one prompt record as JSON"
    )
    prompt_show.add_argument("name")
    _add_database_argument(prompt_show)
    prompt_show.set_defaults(handler=_prompt_show)

    prompt_approve = prompt_sub.add_parser(
        "approve", help="decide a pending prompt candidate"
    )
    prompt_approve.add_argument("name")
    prompt_approve.add_argument("version")
    prompt_approve.add_argument("--reviewer", required=True)
    prompt_approve.add_argument("--reject", action="store_true")
    prompt_approve.add_argument("--reason")
    _add_repo_database_arguments(prompt_approve)
    prompt_approve.set_defaults(handler=_prompt_approve)

    prompt_rollback = prompt_sub.add_parser(
        "rollback", help="move the prompt release pointer to an older version"
    )
    prompt_rollback.add_argument("name")
    prompt_rollback.add_argument("--to", required=True)
    prompt_rollback.add_argument("--reviewer", required=True)
    prompt_rollback.add_argument("--reason")
    _add_repo_database_arguments(prompt_rollback)
    prompt_rollback.set_defaults(handler=_prompt_rollback)

    prompt_files = prompt_sub.add_parser(
        "files", help="print one released prompt bundle as JSON"
    )
    prompt_files.add_argument("name")
    prompt_files.add_argument("--version")
    _add_repo_database_arguments(prompt_files)
    prompt_files.add_argument("--json", action="store_true")
    prompt_files.set_defaults(handler=_prompt_files)

    materialize_parser = subparsers.add_parser(
        "materialize",
        help="write released skill content into the managed skills root",
    )
    materialize_parser.add_argument("name", nargs="?")
    _add_repo_database_arguments(materialize_parser)
    _add_events_ledger_arguments(materialize_parser)
    materialize_parser.add_argument("--json", action="store_true")
    materialize_parser.set_defaults(handler=_materialize)

    diff_parser = subparsers.add_parser(
        "diff", help="review file changes between two asset versions"
    )
    diff_parser.add_argument("name")
    diff_parser.add_argument(
        "--from", dest="from_version", required=True, metavar="VERSION"
    )
    diff_parser.add_argument(
        "--to", dest="to_version", required=True, metavar="VERSION"
    )
    diff_parser.add_argument(
        "--kind", choices=["skill", "workflow", "prompt"], default="skill"
    )
    _add_repo_argument(diff_parser)
    diff_parser.set_defaults(handler=_diff)

    model_parser = subparsers.add_parser(
        "model", help="manage model capability profiles"
    )
    model_sub = model_parser.add_subparsers(
        dest="model_command", required=True
    )
    model_import = model_sub.add_parser(
        "import", help="upsert one model profile from a JSON file"
    )
    model_import.add_argument("file", type=Path)
    _add_database_argument(model_import)
    model_import.set_defaults(handler=_model_import)

    model_list = model_sub.add_parser(
        "list", help="list registered model profiles"
    )
    _add_database_argument(model_list)
    model_list.set_defaults(handler=_model_list)

    model_show = model_sub.add_parser(
        "show", help="print one model profile as JSON"
    )
    model_show.add_argument("model_id")
    _add_database_argument(model_show)
    model_show.set_defaults(handler=_model_show)

    model_delete = model_sub.add_parser(
        "delete", help="remove one model profile"
    )
    model_delete.add_argument("model_id")
    _add_database_argument(model_delete)
    model_delete.set_defaults(handler=_model_delete)

    sync_parser = subparsers.add_parser(
        "sync",
        help=(
            "scan installed skills (default ~/.agents/skills) and record "
            "event-driven lifecycle changes"
        ),
    )
    _add_events_ledger_arguments(sync_parser)
    _add_repo_database_arguments(sync_parser)
    sync_parser.add_argument(
        "--apply",
        action="store_true",
        help="stage valid added/changed skills as pending candidates",
    )
    sync_parser.add_argument(
        "--bump", choices=["major", "minor", "patch"], default="patch"
    )
    sync_parser.add_argument("--initial-version", default="0.1.0")
    sync_parser.add_argument("--dry-run", action="store_true")
    sync_parser.add_argument("--json", action="store_true")
    sync_parser.add_argument("--quiet", action="store_true")
    sync_parser.set_defaults(handler=_sync)

    agents_parser = subparsers.add_parser(
        "agents",
        help="manage skill links for Claude, Codex, and OpenCode roots",
    )
    agents_sub = agents_parser.add_subparsers(
        dest="agents_command", required=True
    )
    agents_status = agents_sub.add_parser(
        "status", help="inspect agent skill-root link state"
    )
    _add_database_argument(agents_status)
    agents_status.add_argument(
        "--skills-root",
        type=Path,
        help="default: $SKILL_REGISTRY_SKILLS_ROOT or ~/.agents/skills",
    )
    agents_status.add_argument("--json", action="store_true")
    agents_status.set_defaults(handler=_agents_status)

    agents_sync = agents_sub.add_parser(
        "sync",
        help="reconcile agent skill links with released registry skills",
    )
    _add_database_argument(agents_sync)
    agents_sync.add_argument(
        "--skills-root",
        type=Path,
        help="default: $SKILL_REGISTRY_SKILLS_ROOT or ~/.agents/skills",
    )
    agents_sync.add_argument("--dry-run", action="store_true")
    agents_sync.add_argument("--json", action="store_true")
    agents_sync.set_defaults(handler=_agents_sync)

    discover_parser = subparsers.add_parser(
        "discover",
        help="discover skills across the central library and agent roots",
    )
    _add_database_argument(discover_parser)
    discover_parser.add_argument(
        "--skills-root",
        type=Path,
        help="default: $SKILL_REGISTRY_SKILLS_ROOT or ~/.agents/skills",
    )
    discover_parser.add_argument("--json", action="store_true")
    discover_parser.set_defaults(handler=_discover)

    audit_parser = subparsers.add_parser(
        "audit",
        help="audit skill files, releases, agent links, hook, and event ledger",
    )
    _add_repo_database_arguments(audit_parser)
    _add_events_ledger_arguments(audit_parser, shared=False)
    audit_parser.add_argument("--json", action="store_true")
    audit_parser.add_argument(
        "--strict",
        action="store_true",
        help="exit nonzero when warnings are present",
    )
    audit_parser.set_defaults(handler=_audit)

    visualize_parser = subparsers.add_parser(
        "visualize",
        aliases=["dashboard"],
        help="render a self-contained HTML or SVG statistics dashboard",
    )
    _add_repo_database_arguments(visualize_parser)
    _add_events_ledger_arguments(visualize_parser)
    visualize_parser.add_argument(
        "--output",
        type=Path,
        default=_DEFAULT_DASHBOARD,
        help="dashboard output path (default: .skill-registry/dashboard.html)",
    )
    visualize_parser.add_argument(
        "--format",
        choices=("html", "svg"),
        default="html",
        help="output format: html dashboard or standalone SVG (default: html)",
    )
    visualize_parser.add_argument("--json", action="store_true")
    visualize_parser.set_defaults(handler=_visualize)

    events_parser = subparsers.add_parser(
        "events", help="inspect lifecycle events or install the skill read hook"
    )
    events_sub = events_parser.add_subparsers(
        dest="events_command", required=True
    )
    events_list = events_sub.add_parser("list", help="list lifecycle events")
    _add_events_ledger_arguments(events_list)
    events_list.add_argument("--skill")
    events_list.add_argument(
        "--event", choices=[kind.value for kind in EventKind]
    )
    events_list.add_argument("--since")
    events_list.add_argument("--limit", type=int, default=50)
    events_list.add_argument("--json", action="store_true")
    events_list.set_defaults(handler=_events_list)

    events_summary = events_sub.add_parser(
        "summary",
        aliases=["report"],
        help="summarize events per skill and event type",
    )
    _add_events_ledger_arguments(events_summary)
    events_summary.add_argument("--since")
    events_summary.add_argument("--json", action="store_true")
    events_summary.set_defaults(handler=_events_summary)

    events_install = events_sub.add_parser(
        "install-hook", help="install or refresh the post-tool skill read hook"
    )
    events_install.add_argument("--hook-dest", type=Path)
    events_install.add_argument(
        "--sync-interval-seconds",
        type=int,
        default=300,
        help="periodic shared-ledger sync timer interval (default: 300)",
    )
    events_install.add_argument("--json", action="store_true")
    events_install.set_defaults(handler=_events_install_hook)

    events_share = events_sub.add_parser(
        "share",
        aliases=["publish"],
        help="publish local lifecycle events to this device's shared ledger shard",
    )
    _add_events_ledger_arguments(events_share)
    events_share.add_argument("--json", action="store_true")
    events_share.set_defaults(handler=_events_share)

    events_sync = events_sub.add_parser(
        "sync",
        help=(
            "publish local events to this device's shared shard, then "
            "commit, pull --rebase, and push the library repository"
        ),
    )
    _add_events_ledger_arguments(events_sync)
    events_sync.add_argument(
        "--no-pull", action="store_true", help="skip the git pull --rebase step"
    )
    events_sync.add_argument(
        "--no-push", action="store_true", help="commit locally without pushing"
    )
    events_sync.add_argument("--json", action="store_true")
    events_sync.set_defaults(handler=_events_sync)

    events_timer = events_sub.add_parser(
        "install-timer",
        help="install a systemd user timer that runs `events sync` periodically",
    )
    events_timer.add_argument("--interval-seconds", type=int, default=300)
    events_timer.add_argument("--unit-dir", type=Path)
    events_timer.add_argument("--executable")
    events_timer.add_argument("--no-enable", action="store_true")
    events_timer.add_argument("--json", action="store_true")
    events_timer.set_defaults(handler=_events_install_timer)

    library_parser = subparsers.add_parser(
        "library",
        help="manage the self-bootstrapping launcher committed in the skills library",
    )
    library_sub = library_parser.add_subparsers(
        dest="library_command", required=True
    )
    library_install = library_sub.add_parser(
        "install-bootstrap",
        help="install or refresh the platform-managed library bootstrap script",
    )
    library_install.add_argument(
        "--skills-root",
        type=Path,
        help="default: $SKILL_REGISTRY_SKILLS_ROOT or ~/.agents/skills",
    )
    library_install.add_argument(
        "--destination",
        type=Path,
        help="default: <skills-root>/bootstrap.sh",
    )
    library_install.add_argument(
        "--sync-repo",
        action="store_true",
        help=(
            "when the skills root is a Git repository, pull (if clean), "
            "commit the refreshed bootstrap.sh, and push to upstream"
        ),
    )
    library_install.add_argument("--json", action="store_true")
    library_install.set_defaults(handler=_library_install_bootstrap)

    search_parser = subparsers.add_parser(
        "search", help="BM25 search over installed skills (skill-router compatible)"
    )
    search_parser.add_argument("query", nargs="+", metavar="TERM")
    search_parser.add_argument("--top", type=int, default=5)
    search_mode = search_parser.add_mutually_exclusive_group()
    search_mode.add_argument("--visible", action="store_true")
    search_mode.add_argument("--hidden", action="store_true")
    search_parser.add_argument(
        "--skills-root",
        type=Path,
        help="default: $SKILL_REGISTRY_SKILLS_ROOT or ~/.agents/skills",
    )
    search_parser.add_argument("--event-log", type=Path)
    search_parser.add_argument(
        "--shared-ledger",
        type=Path,
        help=(
            "shared ledger directory of per-device JSONL shards "
            "(default: $SKILL_REGISTRY_SHARED_LEDGER)"
        ),
    )
    search_parser.add_argument(
        "--usage-aware",
        action="store_true",
        help="blend call/search-bias usage signals into BM25 ranking",
    )
    search_parser.add_argument(
        "--usage-weight",
        type=float,
        help="usage boost weight (implies --usage-aware; default 0.25)",
    )
    search_parser.add_argument("--no-event", action="store_true")
    search_parser.add_argument("--json", action="store_true")
    search_parser.set_defaults(handler=_search)

    usage_parser = subparsers.add_parser(
        "usage", help="usage analytics and search-bias signals"
    )
    usage_sub = usage_parser.add_subparsers(dest="usage_command", required=True)
    usage_report = usage_sub.add_parser(
        "report",
        aliases=["summary"],
        help="report calls and search bias from ledgers, shards, and events",
    )
    _add_events_ledger_arguments(usage_report)
    usage_report.add_argument("--since")
    usage_report.add_argument("--top", type=int, default=25)
    usage_report.add_argument(
        "--sort",
        choices=["calls", "usage_score", "search_bias", "search_priority", "name"],
        default="calls",
        help="order rows by a usage signal (default: calls descending)",
    )
    usage_report.add_argument("--missing", action="store_true")
    usage_report.add_argument("--local-only", action="store_true")
    usage_report.add_argument("--backfill", action="store_true")
    usage_report.add_argument("--search-window-seconds", type=int, default=600)
    usage_report.add_argument("--json", action="store_true")
    usage_report.set_defaults(handler=_usage_report)

    usage_migrate = usage_sub.add_parser(
        "migrate",
        help="import legacy skill-usage reads into the lifecycle event ledger",
    )
    _add_events_ledger_arguments(usage_migrate)
    usage_migrate.add_argument("--dry-run", action="store_true")
    usage_migrate.add_argument("--json", action="store_true")
    usage_migrate.set_defaults(handler=_usage_migrate)

    optimize = subparsers.add_parser(
        "optimize",
        help="ask an external optimizer for a pending skill/workflow candidate",
    )
    optimize.add_argument("name")
    optimize.add_argument(
        "--kind", choices=["skill", "workflow"], default="skill"
    )
    optimize.add_argument("--version")
    optimize.add_argument("--optimizer-command", required=True)
    optimize.add_argument("--optimizer-id")
    optimize.add_argument("--optimizer-cwd", type=Path)
    optimize.add_argument("--timeout", type=float, default=600)
    optimize.add_argument("--target-model", type=Path)
    optimize.add_argument("--task-set", type=Path)
    optimize.add_argument("--feedback", type=Path)
    optimize.add_argument("--metadata", action="append", metavar="NAME=VALUE")
    optimize.add_argument("--output", type=Path)
    optimize.add_argument("--skills-root", type=Path)
    optimize.add_argument("--event-log", type=Path)
    optimize.add_argument(
        "--shared-ledger",
        type=Path,
        help=(
            "shared ledger directory of per-device JSONL shards "
            "(default: $SKILL_REGISTRY_SHARED_LEDGER)"
        ),
    )
    optimize.add_argument(
        "--no-usage",
        action="store_true",
        help="do not attach calls/search-bias signals to skill optimizer requests",
    )
    _add_repo_database_arguments(optimize)
    optimize.set_defaults(handler=_optimize)

    evaluate = subparsers.add_parser(
        "evaluate", help="run the six-configuration upgrade comparison"
    )
    evaluate.add_argument("--skill-dir", type=Path, required=True)
    evaluate.add_argument("--task-set", type=Path, required=True)
    evaluate.add_argument("--old-model", type=Path, required=True)
    evaluate.add_argument("--new-model", type=Path, required=True)
    evaluate.add_argument("--version", required=True)
    evaluate.add_argument(
        "--legacy-file",
        type=Path,
        help="monolithic old-skill instructions; defaults to the SKILL.md body",
    )
    evaluate.add_argument("--artifact-prefix", required=True)
    evaluate.add_argument("--harness-command", required=True)
    evaluate.add_argument("--harness-id")
    evaluate.add_argument(
        "--harness-protocol",
        choices=["json", "acp"],
        default="json",
        help="harness wire protocol (default: json)",
    )
    evaluate.add_argument(
        "--grader-command",
        action="append",
        help=(
            "ACP mode grader command (required with --harness-protocol acp; "
            "repeat to aggregate multiple graders)"
        ),
    )
    evaluate.add_argument(
        "--grader-timeout",
        type=float,
        default=None,
        help="ACP grader timeout in seconds (default: 120)",
    )
    evaluate.add_argument(
        "--acp-permission-policy",
        choices=["deny", "allow-session"],
        default=None,
        help="ACP permission policy (default: deny)",
    )
    evaluate.add_argument("--harness-cwd", type=Path)
    evaluate.add_argument("--timeout", type=float, default=600)
    evaluate.add_argument("--workflow", type=Path)
    evaluate.add_argument("--workflow-version")
    evaluate.add_argument("--evaluator")
    evaluate.add_argument(
        "--adapter-policy",
        choices=[policy.value for policy in AdapterPolicy],
        default=AdapterPolicy.REQUIRE.value,
    )
    evaluate.add_argument("--output", type=Path)
    evaluate.add_argument(
        "--records-dir",
        type=Path,
        help="write per-configuration case JSONL under <DIR>/<RUN_ID>/",
    )
    evaluate.add_argument(
        "--run-id",
        help="run directory name for --records-dir (default: UTC timestamp + random suffix)",
    )
    evaluate.add_argument(
        "--trace-dir",
        type=Path,
        help="persist harness trace_payload objects under this directory keyed by trace_ref",
    )
    evaluate.set_defaults(handler=_evaluate)

    ingest = subparsers.add_parser(
        "ingest",
        help="ingest evaluate summaries and case JSONL into an analysis SQLite DB",
    )
    ingest.add_argument("input_dir", type=Path, nargs="?")
    ingest.add_argument(
        "--input-dir", "--input", dest="input_dir_option", type=Path
    )
    ingest.add_argument(
        "--database",
        "--db",
        "--db-path",
        "--database-path",
        dest="database",
        type=Path,
        default=_DEFAULT_ANALYSIS_DATABASE,
    )
    ingest.add_argument("--batch-id")
    ingest.add_argument("--json", action="store_true", help="print the summary as JSON")
    ingest.add_argument(
        "--fail-on-new-quarantine",
        action="store_true",
        help="exit 2 when this batch adds quarantine or conflict records",
    )
    ingest.add_argument(
        "--dry-run",
        action="store_true",
        help="print pending schema migration changes without ingesting",
    )
    ingest.set_defaults(handler=_ingest)

    report = subparsers.add_parser(
        "report",
        aliases=["analyze"],
        help="recompute metrics and write Markdown/CSV lift analysis",
    )
    _add_report_arguments(report)
    report.set_defaults(handler=_report)

    compare = subparsers.add_parser(
        "compare",
        help="write pairwise model quality/cost/p95 comparisons to report and CSV",
    )
    _add_report_arguments(compare)
    compare.set_defaults(handler=_compare)

    quarantine = subparsers.add_parser(
        "quarantine", help="inspect isolated evaluation records"
    )
    quarantine_sub = quarantine.add_subparsers(
        dest="quarantine_command", required=True
    )
    quarantine_list = quarantine_sub.add_parser(
        "list", help="list quarantine/conflict issues with filters"
    )
    quarantine_list.add_argument("database_path", type=Path, nargs="?")
    quarantine_list.add_argument(
        "--database",
        "--db",
        "--db-path",
        dest="database_option",
        type=Path,
    )
    quarantine_list.add_argument(
        "--reason-code",
        "--reason",
        dest="reason_codes",
        action="append",
        help="filter by exact reason code; repeat for multiple codes",
    )
    quarantine_list.add_argument(
        "--source-file",
        "--source",
        dest="source_file",
        help="filter by substring of the recorded source file path",
    )
    quarantine_list.add_argument("--limit", type=int, default=20)
    quarantine_list.add_argument("--json", action="store_true")
    quarantine_list.set_defaults(handler=_quarantine_list)

    migrate = subparsers.add_parser(
        "migrate", help="inspect or apply analysis schema migrations"
    )
    migrate.add_argument(
        "--database",
        "--db",
        "--db-path",
        dest="database",
        type=Path,
        default=_DEFAULT_ANALYSIS_DATABASE,
    )
    migrate.add_argument("--dry-run", action="store_true")
    migrate.add_argument("--json", action="store_true")
    migrate.set_defaults(handler=_migrate)

    show = subparsers.add_parser("show", help="print one skill record as JSON")
    show.add_argument("name")
    _add_database_argument(show)
    show.set_defaults(handler=_show)

    files_parser = subparsers.add_parser(
        "files", help="print one released asset bundle as JSON"
    )
    files_parser.add_argument("name")
    files_parser.add_argument(
        "--kind", choices=["skill", "workflow", "prompt"], default="skill"
    )
    files_parser.add_argument("--version")
    _add_repo_database_arguments(files_parser)
    files_parser.add_argument("--json", action="store_true")
    files_parser.set_defaults(handler=_files)

    rollback = subparsers.add_parser(
        "rollback", help="move the release pointer to an older version"
    )
    rollback.add_argument("name")
    rollback.add_argument("--to", required=True)
    rollback.add_argument("--reviewer", required=True)
    rollback.add_argument("--reason")
    _add_repo_database_arguments(rollback)
    rollback.set_defaults(handler=_rollback)

    approve = subparsers.add_parser("approve", help="decide a pending candidate")
    approve.add_argument("name")
    approve.add_argument("version")
    approve.add_argument("--reviewer", required=True)
    approve.add_argument("--reject", action="store_true")
    approve.add_argument("--reason")
    _add_repo_database_arguments(approve)
    approve.set_defaults(handler=_approve)

    add_evolution_commands(subparsers)
    add_agentopt_commands(subparsers)
    add_runtime_commands(subparsers)
    add_automation_commands(subparsers)
    add_interop_commands(subparsers)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except (LifecycleError, ValidationError, OSError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
