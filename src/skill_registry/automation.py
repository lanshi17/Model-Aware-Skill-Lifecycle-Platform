"""Event-driven reconciler that keeps the installed skill library converged."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from skill_registry.agents import AgentSyncReport, sync_agent_roots
from skill_registry.domain.errors import LifecycleError
from skill_registry.domain.revision import CandidateRevision, ValidationOutcome
from skill_registry.domain.types import SemVer
from skill_registry.events import (
    EventKind,
    EventLedger,
    LifecycleEvent,
    create_event,
    resolve_event_log,
)
from skill_registry.installed import (
    ImportOutcome,
    content_hash,
    sync_installed,
)
from skill_registry.ports import ContentStore
from skill_registry.service import SkillService
from skill_registry.storage.git import GitContentStore
from skill_registry.storage.records import (
    RecordStatus,
    SkillRecord,
    WorkflowRecord,
)
from skill_registry.storage.sqlite import SqliteMetadataRegistry
from skill_registry.watcher import InotifyWatcher
from skill_registry.workflow_service import WorkflowService

_SKIP_MATERIALIZE_EVENTS = frozenset(
    {
        EventKind.SKILL_INVALID,
        EventKind.SKILL_REMOVED,
        EventKind.SKILL_IMPORT_FAILED,
    }
)


class AutomationError(LifecycleError):
    """Automation could not materialize or reconcile one asset."""


@dataclass(frozen=True)
class AutomationPolicy:
    """Configured policy for one event-driven automation cycle."""

    reviewer: str = "skill-registry-automation"
    auto_approve: bool = True
    auto_retire: bool = True
    materialize: bool = True
    sync_agents: bool = True
    bump: str = "patch"
    initial_version: SemVer = "0.1.0"
    evaluator_command: tuple[str, ...] | None = None
    evaluator_timeout_seconds: float = 600.0


@dataclass(frozen=True)
class AutomationReport:
    """Outcome of one automation reconciliation cycle."""

    skills_root: str
    scanned: int
    valid: int
    invalid: int
    staged: tuple[ImportOutcome, ...]
    approved: tuple[str, ...]
    rejected: tuple[str, ...]
    retired: tuple[str, ...]
    materialized: tuple[str, ...]
    agents: AgentSyncReport | None
    errors: tuple[str, ...]
    dry_run: bool


def _release_files(
    content_store: ContentStore,
    record: SkillRecord,
) -> tuple[dict[str, bytes], str]:
    current = record.release.current
    if current is None:
        raise AutomationError(f"skill {record.name!r} has no released revision")
    prefix = f"skills/{record.name}/"
    files: dict[str, bytes] = {}
    raw_files = content_store.read_revision(current.content_ref)
    for path, content in sorted(raw_files.items()):
        if not path.startswith(prefix):
            continue
        relative = path[len(prefix) :]
        parts = Path(relative).parts
        if not relative or not parts or any(
            part in {"", ".", ".."} for part in parts
        ):
            raise AutomationError(
                f"release {record.name}@{current.version} has unsafe path {path!r}"
            )
        files[relative] = (
            content.encode("utf-8") if isinstance(content, str) else content
        )
    if not files:
        raise AutomationError(
            f"release {record.name}@{current.version} contains no skill files"
        )
    return files, content_hash(raw_files)


def materialize_skill_release(
    content_store: ContentStore,
    record: SkillRecord,
    skills_root: Path | str,
) -> bool:
    """Write the active release bundle into ``skills_root/<name>``."""
    if record.status is not RecordStatus.ACTIVE:
        return False
    files, _digest = _release_files(content_store, record)
    target = Path(skills_root).expanduser() / record.name
    if target.is_symlink():
        raise AutomationError(
            f"refusing to materialize over symlink {target}"
        )
    if target.exists() and not target.is_dir():
        raise AutomationError(f"skill target {target} is not a directory")
    target.mkdir(parents=True, exist_ok=True)
    expected = set(files)
    changed = False
    for relative, data in files.items():
        destination = target / relative
        if destination.is_symlink():
            destination.unlink()
        if destination.is_file() and destination.read_bytes() == data:
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
        changed = True
    for existing in sorted(
        target.rglob("*"), key=lambda path: len(path.parts), reverse=True
    ):
        relative = existing.relative_to(target).as_posix()
        if existing.is_file() or existing.is_symlink():
            if relative not in expected:
                existing.unlink()
                changed = True
        elif existing.is_dir():
            with suppress(OSError):
                existing.rmdir()
    return changed


def _bundle_text_files(
    content_store: ContentStore,
    content_ref: Any,
) -> dict[str, str]:
    files: dict[str, str] = {}
    for path, content in sorted(
        content_store.read_revision(content_ref).items()
    ):
        try:
            files[path] = (
                content.decode("utf-8")
                if isinstance(content, bytes)
                else content
            )
        except UnicodeDecodeError as exc:
            raise AutomationError(
                f"candidate content contains non-UTF-8 file {path!r}"
            ) from exc
    return files


def _run_candidate_evaluator(
    command: tuple[str, ...],
    request: dict[str, Any],
    *,
    timeout_seconds: float,
) -> tuple[bool, str]:
    if timeout_seconds <= 0:
        raise AutomationError("evaluator_timeout_seconds must be positive")
    try:
        completed = subprocess.run(
            list(command),
            input=json.dumps(request, sort_keys=True, allow_nan=False),
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
    except FileNotFoundError as exc:
        raise AutomationError(
            f"candidate evaluator command {command[0]!r} was not found"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise AutomationError(
            f"candidate evaluator exceeded {timeout_seconds:g}s"
        ) from exc
    except OSError as exc:
        raise AutomationError(f"candidate evaluator failed: {exc}") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise AutomationError(
            f"candidate evaluator exited {completed.returncode}: "
            f"{detail or 'no output'}"
        )
    stdout = completed.stdout.strip()
    if not stdout:
        raise AutomationError("candidate evaluator printed nothing")
    try:
        payload: Any = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise AutomationError(
            f"candidate evaluator output is not JSON: {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise AutomationError("candidate evaluator output must be a JSON object")
    approved = payload.get("approved")
    reason = payload.get("reason", "")
    if not isinstance(approved, bool):
        raise AutomationError(
            "candidate evaluator output needs a boolean approved field"
        )
    if not isinstance(reason, str):
        raise AutomationError(
            "candidate evaluator output reason must be a string"
        )
    return approved, reason.strip()


def _append_event(
    ledger: EventLedger | None,
    kind: EventKind,
    skill: str,
    *,
    detail: str,
    data: dict[str, Any],
) -> None:
    if ledger is None:
        return
    ledger.append(
        create_event(kind, skill=skill, source="automation", detail=detail, data=data)
    )


class AutomationEngine:
    """Reconcile installed skills, approvals, materialization, and agent links."""

    def __init__(
        self,
        skills_root: Path | str,
        repo: Path | str,
        database: Path | str,
        policy: AutomationPolicy | None = None,
    ) -> None:
        self.skills_root = Path(skills_root).expanduser()
        self.repo = Path(repo).expanduser()
        self.database = Path(database).expanduser()
        self.policy = policy or AutomationPolicy()

    def run_cycle(self, *, dry_run: bool = False) -> AutomationReport:
        """Scan, stage, approve, materialize, and link in one cycle."""
        ledger_path = resolve_event_log(None, skills_root=self.skills_root)
        ledger = None if ledger_path is None else EventLedger(ledger_path)
        if dry_run:
            sync_result = sync_installed(
                self.skills_root,
                ledger,
                dry_run=True,
                apply=False,
                bump=self.policy.bump,
                initial_version=self.policy.initial_version,
            )
            return AutomationReport(
                skills_root=str(self.skills_root),
                scanned=sync_result.scanned,
                valid=sync_result.valid,
                invalid=sync_result.invalid,
                staged=(),
                approved=(),
                rejected=(),
                retired=(),
                materialized=(),
                agents=None,
                errors=sync_result.errors,
                dry_run=True,
            )
        self.database.parent.mkdir(parents=True, exist_ok=True)
        store = GitContentStore(self.repo)
        store.init()
        registry = SqliteMetadataRegistry(self.database)
        errors: list[str] = []
        approved: list[str] = []
        rejected: list[str] = []
        retired: list[str] = []
        materialized: list[str] = []
        try:
            sync_result = sync_installed(
                self.skills_root,
                ledger,
                dry_run=False,
                apply=True,
                content_store=store,
                registry=registry,
                bump=self.policy.bump,
                initial_version=self.policy.initial_version,
            )
            errors.extend(sync_result.errors)
            skipped = {
                event.skill
                for event in sync_result.events
                if event.event in _SKIP_MATERIALIZE_EVENTS and event.skill
            }
            service = SkillService(store, registry)
            workflow_service = WorkflowService(store, registry)
            if self.policy.auto_retire:
                self._retire_removed(
                    sync_result.events, service, ledger, retired, errors
                )
            if self.policy.auto_approve:
                self._approve_pending(
                    store,
                    service,
                    workflow_service,
                    registry,
                    ledger,
                    approved,
                    rejected,
                    errors,
                )
            if self.policy.materialize:
                self._materialize(
                    store,
                    registry,
                    ledger,
                    skipped,
                    materialized,
                    errors,
                )
        finally:
            registry.close()
        agents: AgentSyncReport | None = None
        if self.policy.sync_agents:
            try:
                agents = sync_agent_roots(
                    skills_root=self.skills_root,
                    database=self.database,
                    dry_run=False,
                )
            except LifecycleError as exc:
                errors.append(f"agents sync: {exc}")
        return AutomationReport(
            skills_root=str(self.skills_root),
            scanned=sync_result.scanned,
            valid=sync_result.valid,
            invalid=sync_result.invalid,
            staged=sync_result.imported,
            approved=tuple(approved),
            rejected=tuple(rejected),
            retired=tuple(retired),
            materialized=tuple(materialized),
            agents=agents,
            errors=tuple(errors),
            dry_run=False,
        )

    def _retire_removed(
        self,
        events: tuple[LifecycleEvent, ...],
        service: SkillService,
        ledger: EventLedger | None,
        retired: list[str],
        errors: list[str],
    ) -> None:
        for event in events:
            if event.event is not EventKind.SKILL_REMOVED or not event.skill:
                continue
            name = event.skill
            record = service.get_skill(name)
            if record.status is RecordStatus.RETIRED:
                continue
            try:
                service.retire_skill(name)
            except LifecycleError as exc:
                errors.append(f"retire {name}: {exc}")
                continue
            retired.append(name)
            current = record.release.current
            _append_event(
                ledger,
                EventKind.SKILL_RETIRED,
                name,
                detail=f"auto-retired {name} after removal from installed skills",
                data={
                    "reviewer": self.policy.reviewer,
                    "reason": "removed from installed skills root",
                    "superseded_by": None,
                    "version": None if current is None else current.version,
                },
            )

    def _approve_pending(
        self,
        store: GitContentStore,
        service: SkillService,
        workflow_service: WorkflowService,
        registry: SqliteMetadataRegistry,
        ledger: EventLedger | None,
        approved: list[str],
        rejected: list[str],
        errors: list[str],
    ) -> None:
        for record in registry.list_skills():
            rejected_versions = {
                item.version for item in record.release.rejections
            }
            for candidate in tuple(record.candidates):
                if candidate.version in rejected_versions:
                    continue
                try:
                    decision, rationale = self._candidate_decision(
                        store, record, candidate
                    )
                    updated = service.decide_skill(
                        record.name,
                        candidate.version,
                        reviewer=self.policy.reviewer,
                        replay=decision,
                        approval=decision,
                        rationale=rationale,
                    )
                except LifecycleError as exc:
                    errors.append(
                        f"approve {record.name}@{candidate.version}: {exc}"
                    )
                    continue
                self._record_decision(
                    ledger,
                    asset_kind="skill",
                    name=record.name,
                    version=candidate.version,
                    updated=updated,
                    approved=approved,
                    rejected=rejected,
                )
        for workflow_record in registry.list_workflows():
            rejected_versions = {
                item.version for item in workflow_record.release.rejections
            }
            for candidate in tuple(workflow_record.candidates):
                if candidate.version in rejected_versions:
                    continue
                try:
                    decision, rationale = self._candidate_decision(
                        store, workflow_record, candidate
                    )
                    updated_workflow = workflow_service.decide_workflow(
                        workflow_record.name,
                        candidate.version,
                        reviewer=self.policy.reviewer,
                        replay=decision,
                        approval=decision,
                        rationale=rationale,
                    )
                except LifecycleError as exc:
                    errors.append(
                        f"approve workflow "
                        f"{workflow_record.name}@{candidate.version}: {exc}"
                    )
                    continue
                self._record_decision(
                    ledger,
                    asset_kind="workflow",
                    name=workflow_record.name,
                    version=candidate.version,
                    updated=updated_workflow,
                    approved=approved,
                    rejected=rejected,
                )

    def _candidate_decision(
        self,
        store: GitContentStore,
        record: SkillRecord | WorkflowRecord,
        candidate: CandidateRevision,
    ) -> tuple[ValidationOutcome, str]:
        command = self.policy.evaluator_command
        if command is None:
            return (
                ValidationOutcome.PASSED,
                "auto-approved by SkillRegistry automation policy",
            )
        current = record.release.current
        base_files: dict[str, str] = {}
        if current is not None:
            base_files = _bundle_text_files(store, current.content_ref)
        request = {
            "asset_kind": candidate.asset_kind.value,
            "asset_name": candidate.asset_name,
            "base_version": None if current is None else current.version,
            "candidate_version": candidate.version,
            "base_files": base_files,
            "candidate_files": _bundle_text_files(
                store, candidate.content_ref
            ),
            "metadata": {"reviewer": self.policy.reviewer},
        }
        approved, reason = _run_candidate_evaluator(
            command,
            request,
            timeout_seconds=self.policy.evaluator_timeout_seconds,
        )
        outcome = (
            ValidationOutcome.PASSED if approved else ValidationOutcome.FAILED
        )
        default = (
            "approved by candidate evaluator"
            if approved
            else "rejected by candidate evaluator"
        )
        return outcome, reason or default

    def _record_decision(
        self,
        ledger: EventLedger | None,
        *,
        asset_kind: str,
        name: str,
        version: str,
        updated: SkillRecord | WorkflowRecord,
        approved: list[str],
        rejected: list[str],
    ) -> None:
        current = updated.release.current
        promoted = current is not None and current.version == version
        kind = (
            EventKind.CANDIDATE_PROMOTED
            if promoted
            else EventKind.CANDIDATE_REJECTED
        )
        status = "promoted" if promoted else "rejected"
        _append_event(
            ledger,
            kind,
            name,
            detail=f"{status}: {name}@{version}",
            data={
                "asset_kind": asset_kind,
                "version": version,
                "reviewer": self.policy.reviewer,
            },
        )
        if promoted:
            approved.append(f"{name}@{version}")
        else:
            rejected.append(f"{name}@{version}")

    def _materialize(
        self,
        store: GitContentStore,
        registry: SqliteMetadataRegistry,
        ledger: EventLedger | None,
        skipped: set[str],
        materialized: list[str],
        errors: list[str],
    ) -> None:
        for record in registry.list_skills():
            if record.name in skipped:
                continue
            if record.status is not RecordStatus.ACTIVE:
                continue
            if record.release.current is None:
                continue
            try:
                changed = materialize_skill_release(
                    store, record, self.skills_root
                )
            except (LifecycleError, OSError) as exc:
                errors.append(f"materialize {record.name}: {exc}")
                continue
            if not changed:
                continue
            current = record.release.current
            if current is None:
                continue
            _files, digest = _release_files(store, record)
            materialized.append(record.name)
            _append_event(
                ledger,
                EventKind.SKILL_CHANGED,
                record.name,
                detail=(
                    f"materialized {record.name}@{current.version} "
                    "from released content"
                ),
                data={
                    "content_hash": digest,
                    "status": "valid",
                    "path": str(self.skills_root / record.name),
                    "version": current.version,
                },
            )


def run_watch_loop(
    engine: AutomationEngine,
    *,
    debounce_seconds: float = 0.25,
    max_cycles: int | None = None,
    on_report: Callable[[AutomationReport], None] | None = None,
) -> None:
    """Reconcile initially and then on debounced inotify filesystem events."""
    if debounce_seconds < 0:
        raise AutomationError("debounce_seconds must be non-negative")
    if max_cycles is not None and max_cycles < 1:
        raise AutomationError("max_cycles must be positive when provided")
    cycles = 0

    def run_once() -> None:
        nonlocal cycles
        report = engine.run_cycle()
        cycles += 1
        if on_report is not None:
            on_report(report)

    with InotifyWatcher(engine.skills_root) as watcher:
        run_once()
        try:
            while max_cycles is None or cycles < max_cycles:
                changed = watcher.wait(timeout=None)
                if not changed:
                    continue
                while watcher.wait(timeout=debounce_seconds):
                    pass
                run_once()
        except KeyboardInterrupt:
            return
