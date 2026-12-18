"""Read-only MCP/ACP governance audit for proposals, releases, and MCP events."""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from skill_registry.domain.errors import LifecycleError
from skill_registry.domain.types import SemVer
from skill_registry.events import (
    EventKind,
    LifecycleEvent,
    default_skills_root,
    read_ledger_events,
    resolve_event_log,
    resolve_shared_ledger,
)
from skill_registry.storage.records import SkillRecord, WorkflowRecord
from skill_registry.storage.sqlite import SqliteMetadataRegistry


class GovernanceError(LifecycleError):
    """The governance report could not read local registry/event state."""


class ProposalAuditEntry(BaseModel):
    """Lifecycle status of one staged candidate for audit."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    kind: Literal["skill", "workflow"]
    version: SemVer
    origin: str
    proposed_by: str
    status: Literal["pending", "rejected", "released"]
    created_at: AwareDatetime
    reviewer: str | None = None
    reason: str | None = None
    decided_at: AwareDatetime | None = None


class ReleaseAuditEntry(BaseModel):
    """One promoted release in history with reviewer provenance."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    kind: Literal["skill", "workflow"]
    version: SemVer
    reviewer: str
    rationale: str | None = None
    promoted_at: AwareDatetime
    current: bool


class InteropGovernanceReport(BaseModel):
    """Read-only governance summary for MCP/ACP proposals and telemetry."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    skills_root: str
    database: str | None
    event_log: str | None
    proposals: tuple[ProposalAuditEntry, ...] = ()
    releases: tuple[ReleaseAuditEntry, ...] = ()
    event_sources: Mapping[str, int] = Field(default_factory=dict)
    mcp_event_counts: Mapping[str, int] = Field(default_factory=dict)
    governance_violations: tuple[str, ...] = ()


def _registry_records(
    database: Path | str | None,
) -> tuple[tuple[SkillRecord, ...], tuple[WorkflowRecord, ...]]:
    if database is None:
        return (), ()
    path = Path(database).expanduser()
    if not path.is_file():
        return (), ()
    try:
        with SqliteMetadataRegistry(path) as registry:
            return registry.list_skills(), registry.list_workflows()
    except sqlite3.Error as exc:
        raise GovernanceError(
            f"could not read registry database {path}: {exc}"
        ) from exc


def _proposal_entries(
    record: SkillRecord | WorkflowRecord,
    kind: Literal["skill", "workflow"],
) -> list[ProposalAuditEntry]:
    rejections = {
        rejection.version: rejection for rejection in record.release.rejections
    }
    history = {
        revision.version: revision for revision in record.release.history
    }
    entries: list[ProposalAuditEntry] = []
    for candidate in record.candidates:
        rejection = rejections.get(candidate.version)
        released = history.get(candidate.version)
        if released is not None:
            entries.append(
                ProposalAuditEntry(
                    name=record.name,
                    kind=kind,
                    version=candidate.version,
                    origin=candidate.origin.value,
                    proposed_by=candidate.proposed_by,
                    status="released",
                    created_at=candidate.created_at,
                    reviewer=released.reviewer,
                    reason=released.rationale,
                    decided_at=released.promoted_at,
                )
            )
        elif rejection is not None:
            entries.append(
                ProposalAuditEntry(
                    name=record.name,
                    kind=kind,
                    version=candidate.version,
                    origin=candidate.origin.value,
                    proposed_by=candidate.proposed_by,
                    status="rejected",
                    created_at=candidate.created_at,
                    reviewer=rejection.reviewer,
                    reason=rejection.reason,
                    decided_at=rejection.decided_at,
                )
            )
        else:
            entries.append(
                ProposalAuditEntry(
                    name=record.name,
                    kind=kind,
                    version=candidate.version,
                    origin=candidate.origin.value,
                    proposed_by=candidate.proposed_by,
                    status="pending",
                    created_at=candidate.created_at,
                )
            )
    return entries


def _release_entries(
    record: SkillRecord | WorkflowRecord,
    kind: Literal["skill", "workflow"],
) -> list[ReleaseAuditEntry]:
    current = record.release.current
    return [
        ReleaseAuditEntry(
            name=record.name,
            kind=kind,
            version=revision.version,
            reviewer=revision.reviewer,
            rationale=revision.rationale,
            promoted_at=revision.promoted_at,
            current=current is not None
            and current.version == revision.version,
        )
        for revision in record.release.history
    ]


_ALLOWED_MCP_SOURCES: Mapping[str, frozenset[str]] = {
    EventKind.SKILL_READ.value: frozenset({"mcp", "mcp-resource"}),
    EventKind.SKILL_SEARCH.value: frozenset({"mcp"}),
    EventKind.SKILL_IMPORTED.value: frozenset({"mcp"}),
    EventKind.OPTIMIZER_PROPOSED.value: frozenset({"mcp"}),
}


def _governance_report(
    *,
    skills_root: Path | str | None,
    database: Path | str | None,
    event_log: Path | str | None,
    shared_ledger: Path | str | None,
) -> InteropGovernanceReport:
    root = (
        default_skills_root()
        if skills_root is None
        else Path(skills_root).expanduser()
    )
    skill_records, workflow_records = _registry_records(database)
    proposals: list[ProposalAuditEntry] = []
    releases: list[ReleaseAuditEntry] = []
    for skill_record in skill_records:
        proposals.extend(_proposal_entries(skill_record, "skill"))
        releases.extend(_release_entries(skill_record, "skill"))
    for workflow_record in workflow_records:
        proposals.extend(_proposal_entries(workflow_record, "workflow"))
        releases.extend(_release_entries(workflow_record, "workflow"))
    proposals.sort(key=lambda item: (item.kind, item.name, item.version))
    releases.sort(key=lambda item: (item.kind, item.name, item.version))

    explicit_log = (
        None if event_log is None else Path(event_log).expanduser()
    )
    resolved_log = resolve_event_log(explicit_log, skills_root=root)
    shared = resolve_shared_ledger(shared_ledger, skills_root=root)
    events: tuple[LifecycleEvent, ...] = read_ledger_events(
        resolved_log,
        shared,
        skills_root=root,
    )
    sources = Counter(event.source for event in events)
    mcp_counts = Counter(
        event.event.value
        for event in events
        if event.source in {"mcp", "mcp-resource"}
    )
    violations: list[str] = []
    for event in events:
        if event.source in {"mcp", "mcp-resource"}:
            allowed = _ALLOWED_MCP_SOURCES.get(event.event.value, frozenset())
            if event.source not in allowed:
                violations.append(
                    f"{event.event.value} emitted from forbidden source "
                    f"{event.source!r} at {event.ts.isoformat()}"
                )
    for entry in proposals:
        if (
            entry.proposed_by.startswith("mcp:")
            and entry.origin != "human"
        ):
            violations.append(
                f"mcp proposal {entry.name}@{entry.version} has origin "
                f"{entry.origin!r}"
            )
    database_text = None
    if database is not None:
        path = Path(database).expanduser()
        database_text = str(path) if path.is_file() else None
    return InteropGovernanceReport(
        skills_root=str(root),
        database=database_text,
        event_log=None if resolved_log is None else str(resolved_log),
        proposals=tuple(proposals),
        releases=tuple(releases),
        event_sources=dict(sorted(sources.items())),
        mcp_event_counts=dict(sorted(mcp_counts.items())),
        governance_violations=tuple(sorted(violations)),
    )


def build_governance_report(
    *,
    skills_root: Path | str | None = None,
    database: Path | str | None = None,
    event_log: Path | str | None = None,
    shared_ledger: Path | str | None = None,
) -> InteropGovernanceReport:
    """Build a read-only governance audit for MCP/ACP proposals and events."""
    return _governance_report(
        skills_root=skills_root,
        database=database,
        event_log=event_log,
        shared_ledger=shared_ledger,
    )


def governance_report_json(report: InteropGovernanceReport) -> str:
    """Serialize the governance report as pretty JSON."""
    return report.model_dump_json(indent=2) + "\n"
