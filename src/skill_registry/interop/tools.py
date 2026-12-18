"""Protocol-agnostic tool surface shared by the MCP transport and tests.

Every tool has a pydantic input and output model with ``extra="forbid"``.
Handlers either return the output model or raise :class:`ToolError`, which the
MCP transport turns into an ``isError`` tool result. Write tools are only
registered when the corresponding server flag is enabled; no tool can approve,
retire, roll back, merge, split, or sync releases.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlsplit

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    RootModel,
    ValidationError,
    field_validator,
)

from skill_registry.agentopt.models import AgentOptComponent
from skill_registry.agents import AgentRootReport, plan_agent_roots
from skill_registry.audit import AuditFinding, build_audit_report
from skill_registry.discovery import (
    DiscoveredSkill,
    discover_skills,
)
from skill_registry.domain.errors import LifecycleError
from skill_registry.domain.revision import RevisionOrigin
from skill_registry.domain.types import (
    SemVer,
    SkillName,
    validate_skill_name,
)
from skill_registry.events import (
    EventKind,
    EventLedger,
    EventSummary,
    LifecycleEvent,
    append_shared_event,
    create_event,
    parse_since,
    read_ledger_events,
    resolve_event_log,
    resolve_shared_ledger,
    summarize_events,
)
from skill_registry.evolution import (
    EvolutionExperiment,
    EvolutionOrchestrator,
)
from skill_registry.execution.models import TaskSet
from skill_registry.execution.tasksets import load_task_set
from skill_registry.interop.limits import FileBoundaryError, read_utf8_bounded
from skill_registry.optimization.adapter import SubprocessOptimizer
from skill_registry.routing import SkillRouteHit, VisibilityMode, search_skills
from skill_registry.service import SkillService
from skill_registry.spec.bundle import parse_skill_bundle
from skill_registry.spec.report import ValidationIssue
from skill_registry.spec.skill_md import parse_skill_markdown
from skill_registry.storage.experiments import SqliteExperimentStore
from skill_registry.storage.git import GitContentStore
from skill_registry.storage.records import (
    RecordStatus,
    SkillRecord,
    WorkflowRecord,
)
from skill_registry.storage.sqlite import SqliteMetadataRegistry
from skill_registry.usage import (
    SkillUsageStats,
    UsageReport,
    build_usage_report,
)

_MAX_PROPOSAL_FILES = 64
_MAX_PROPOSAL_BYTES = 512 * 1024


class ToolError(LifecycleError):
    """A tool request failed in a way the MCP caller can report to a model."""

    def __init__(
        self,
        message: str,
        *,
        findings: Sequence[ValidationIssue] = (),
    ) -> None:
        super().__init__(message)
        self.findings = tuple(findings)


@dataclass
class ToolContext:
    """Runtime configuration captured when ``mcp serve`` starts."""

    skills_root: Path
    repo: Path
    database: Path
    experiments_db: Path
    event_log: Path | None = None
    shared_ledger: Path | None = None
    enable_propose: bool = False
    task_set_roots: tuple[Path, ...] = ()
    optimizer_commands: tuple[tuple[str, ...], ...] = ()
    optimizer_timeout: float = 600.0
    client_name: str | None = None


class ToolOutput(BaseModel):
    """Base class for object-shaped tool outputs."""

    model_config = ConfigDict(extra="forbid")

    def summary(self) -> str:
        return json.dumps(
            self.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
        )


class SkillSearchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=500)
    top: int = Field(default=5, ge=1, le=50)
    mode: Literal["all", "visible", "hidden"] = "all"
    usage_weight: float = Field(default=0.0, ge=0.0, le=2.0)

    @field_validator("query")
    @classmethod
    def _query_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("query must not be blank")
        return value


class SkillSearchOutput(ToolOutput):
    hits: tuple[SkillRouteHit, ...]


class SkillReadInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: SkillName
    path: str = Field(default="SKILL.md", min_length=1)


class SkillReadOutput(ToolOutput):
    name: str
    path: str
    content: str
    frontmatter: Mapping[str, Any]


class SkillListInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["active", "retired"] | None = None


class SkillListItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    status: str
    version: str | None = None
    description: str


class SkillListOutput(RootModel[tuple[SkillListItem, ...]]):
    def summary(self) -> str:
        return json.dumps(self.model_dump(mode="json"), ensure_ascii=False)


class SkillShowInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: SkillName


class SkillShowOutput(RootModel[dict[str, Any]]):
    def summary(self) -> str:
        return f"skill {self.root.get('name')} record"


class SkillUsageReportInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    since: str | None = None
    sort: Literal[
        "calls", "usage_score", "search_bias", "search_priority", "name"
    ] = "calls"
    top: int | None = Field(default=None, ge=1)
    missing: bool = False
    local_only: bool = False


class SkillUsageReportOutput(RootModel[UsageReport]):
    def summary(self) -> str:
        return (
            f"usage report: {self.root.distinct_skills} skills, "
            f"{self.root.total_calls} calls"
        )


class SkillEventsSummaryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    since: str | None = None


class SkillEventsSummaryOutput(RootModel[EventSummary]):
    def summary(self) -> str:
        return f"events summary: {self.root.total} events"


class SkillEventsListInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    skill: str | None = None
    event: EventKind | None = None
    since: str | None = None
    limit: int = Field(default=50, ge=1, le=500)


class SkillEventsListOutput(RootModel[tuple[LifecycleEvent, ...]]):
    def summary(self) -> str:
        return f"{len(self.root)} events"


class SkillDiscoverInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DiscoveredSkillOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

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


class SkillDiscoverOutput(ToolOutput):
    skills_root: str
    database: str | None
    roots: tuple[str, ...]
    skills: tuple[DiscoveredSkillOutput, ...]
    duplicate_names: tuple[str, ...]
    counts: Mapping[str, int]

    def summary(self) -> str:
        return f"discovered {len(self.skills)} skills"


class SkillAuditInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    strict: bool = False


class AuditFindingOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    severity: str
    code: str
    message: str
    asset: str | None = None
    path: str | None = None


class SkillAuditOutput(ToolOutput):
    ok: bool
    errors: int
    warnings: int
    findings: tuple[AuditFindingOutput, ...]

    def summary(self) -> str:
        return (
            f"audit ok={self.ok} errors={self.errors} "
            f"warnings={self.warnings}"
        )


class SkillAgentsStatusInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AgentRootReportOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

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


class SkillAgentsStatusOutput(RootModel[tuple[AgentRootReportOutput, ...]]):
    def summary(self) -> str:
        return f"{len(self.root)} agent roots"


class SkillProposeCandidateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: SkillName
    version: SemVer
    files: dict[str, str] = Field(min_length=1, max_length=_MAX_PROPOSAL_FILES)
    rationale: str = Field(min_length=1)
    proposed_by: str = Field(default="mcp-agent", min_length=1)

    @field_validator("files")
    @classmethod
    def _valid_files(cls, value: dict[str, str]) -> dict[str, str]:
        total = 0
        for path, text in value.items():
            if not path.strip():
                raise ValueError("file paths must not be blank")
            total += len(text.encode("utf-8"))
        if total > _MAX_PROPOSAL_BYTES:
            raise ValueError(
                f"proposed files exceed {_MAX_PROPOSAL_BYTES} bytes"
            )
        return value


class SkillProposeCandidateOutput(ToolOutput):
    status: str
    name: str
    version: str
    validation: Mapping[str, Any]


class SkillPendingListInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: SkillName | None = None
    kind: Literal["skill", "workflow"] | None = None


class SkillPendingItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    version: str
    origin: str
    proposed_by: str
    created_at: AwareDatetime


class SkillPendingListOutput(RootModel[tuple[SkillPendingItem, ...]]):
    def summary(self) -> str:
        return f"{len(self.root)} pending candidates"


class SkillOptimizeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: SkillName
    kind: Literal["skill", "workflow"] = "skill"
    component: Literal["skill-opt", "skillopt-sleep"] = "skill-opt"
    task_set: str | None = None
    feedback: Mapping[str, Any] = Field(default_factory=dict)
    metadata: Mapping[str, str] = Field(default_factory=dict)


class SkillOptimizeOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    experiment_id: str
    status: str
    asset_name: str | None = None
    candidate_version: str | None = None
    summary: str


class ResourceContent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    uri: str
    mimeType: str
    text: str


class ResourceReadOutput(ToolOutput):
    contents: tuple[ResourceContent, ...]


@contextmanager
def _open_registry(ctx: ToolContext) -> Iterator[SqliteMetadataRegistry]:
    ctx.database.parent.mkdir(parents=True, exist_ok=True)
    registry = SqliteMetadataRegistry(ctx.database)
    try:
        yield registry
    finally:
        registry.close()


@contextmanager
def _open_platform(
    ctx: ToolContext,
) -> Iterator[tuple[GitContentStore, SqliteMetadataRegistry]]:
    ctx.database.parent.mkdir(parents=True, exist_ok=True)
    store = GitContentStore(ctx.repo)
    store.init()
    registry = SqliteMetadataRegistry(ctx.database)
    try:
        yield store, registry
    finally:
        registry.close()


def _event_targets(
    ctx: ToolContext,
) -> tuple[Path | None, Path | None]:
    explicit = None if ctx.event_log is None else ctx.event_log.expanduser()
    path = resolve_event_log(explicit, skills_root=ctx.skills_root)
    shared = resolve_shared_ledger(
        ctx.shared_ledger, skills_root=ctx.skills_root
    )
    return path, shared


def _write_event(
    ctx: ToolContext,
    event: EventKind,
    *,
    skill: str | None,
    source: str,
    detail: str = "",
    data: Mapping[str, Any] | None = None,
) -> None:
    path, shared = _event_targets(ctx)
    if path is None and shared is None:
        return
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


def _emit_soft(
    ctx: ToolContext,
    event: EventKind,
    *,
    skill: str | None,
    source: str,
    detail: str = "",
    data: Mapping[str, Any] | None = None,
) -> None:
    try:
        _write_event(
            ctx,
            event,
            skill=skill,
            source=source,
            detail=detail,
            data=data,
        )
    except (LifecycleError, OSError) as exc:
        print(
            f"warning: could not record {event.value} event: {exc}",
            file=sys.stderr,
        )


def _emit_required(
    ctx: ToolContext,
    event: EventKind,
    *,
    skill: str | None,
    source: str,
    detail: str = "",
    data: Mapping[str, Any] | None = None,
) -> None:
    try:
        _write_event(
            ctx,
            event,
            skill=skill,
            source=source,
            detail=detail,
            data=data,
        )
    except (LifecycleError, OSError) as exc:
        raise ToolError(
            f"could not record {event.value} event: {exc}"
        ) from exc


def _read_only_events(
    ctx: ToolContext,
    *,
    skill: str | None = None,
    event: EventKind | None = None,
    since: datetime | None = None,
) -> tuple[LifecycleEvent, ...]:
    explicit = None if ctx.event_log is None else ctx.event_log.expanduser()
    path = resolve_event_log(explicit, skills_root=ctx.skills_root)
    shared = resolve_shared_ledger(
        ctx.shared_ledger, skills_root=ctx.skills_root
    )
    return read_ledger_events(
        path,
        shared,
        skills_root=ctx.skills_root,
        skill=skill,
        event=event,
        since=since,
    )


def _search_data(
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


def skill_search(ctx: ToolContext, params: SkillSearchInput) -> SkillSearchOutput:
    query = params.query.strip()
    mode = VisibilityMode(params.mode)
    usage_map: dict[str, SkillUsageStats] | None = None
    if params.usage_weight > 0:
        report = build_usage_report(
            skills_root=ctx.skills_root,
            event_log=ctx.event_log,
            shared_ledger=ctx.shared_ledger,
        )
        usage_map = {item.skill: item for item in report.skills}
    hits = search_skills(
        ctx.skills_root,
        query,
        top=params.top,
        mode=mode,
        usage=usage_map,
        usage_weight=params.usage_weight,
    )
    _emit_soft(
        ctx,
        EventKind.SKILL_SEARCH,
        skill=None,
        source="mcp",
        detail=query,
        data=_search_data(
            query,
            mode=mode,
            top=params.top,
            usage_weight=params.usage_weight,
            hits=hits,
        ),
    )
    return SkillSearchOutput(hits=hits)


def _safe_relative(path: str) -> str:
    if not path or path.startswith("/") or "\\" in path or "\x00" in path:
        raise ToolError(f"invalid skill file path {path!r}")
    parts = Path(path).parts
    if any(part in ("", ".", "..") for part in parts):
        raise ToolError(f"invalid skill file path {path!r}")
    return "/".join(parts)


def _skill_directory(ctx: ToolContext, name: str) -> tuple[Path, Path]:
    try:
        validate_skill_name(name)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    root = ctx.skills_root.expanduser().resolve()
    directory = (root / name).resolve()
    if not directory.is_relative_to(root):
        raise ToolError(f"skill {name!r} escapes the skills root")
    if not (directory / "SKILL.md").is_file():
        raise ToolError(f"skill {name!r} is not installed under {root}")
    return root, directory


def _read_skill_file(
    ctx: ToolContext, name: str, path: str
) -> tuple[str, str, Mapping[str, Any]]:
    root, directory = _skill_directory(ctx, name)
    relative = _safe_relative(path)
    target = (directory / relative).resolve()
    if not target.is_relative_to(directory) or not target.is_relative_to(root):
        raise ToolError(f"skill file {path!r} escapes the skill directory")
    if not target.is_file():
        raise ToolError(f"skill file {name}/{path} does not exist")
    try:
        content = read_utf8_bounded(
            target,
            label=f"skill file {name}/{path}",
        )
    except FileBoundaryError as exc:
        raise ToolError(str(exc)) from exc
    skill_md = directory / "SKILL.md"
    try:
        skill_md_text = read_utf8_bounded(
            skill_md,
            label=f"skill {name}/SKILL.md",
        )
        document = parse_skill_markdown(
            skill_md_text, allow_extensions=True
        )
    except (FileBoundaryError, LifecycleError, ValidationError) as exc:
        raise ToolError(
            f"skill {name!r} has an invalid SKILL.md: {exc}"
        ) from exc
    frontmatter = document.frontmatter.model_dump(
        mode="json", by_alias=True, exclude_none=True
    )
    return relative, content, frontmatter


def skill_read(ctx: ToolContext, params: SkillReadInput) -> SkillReadOutput:
    relative, content, frontmatter = _read_skill_file(
        ctx, params.name, params.path
    )
    _emit_soft(
        ctx,
        EventKind.SKILL_READ,
        skill=params.name,
        source="mcp",
        detail=f"skill://{params.name}/{relative}",
    )
    return SkillReadOutput(
        name=params.name,
        path=relative,
        content=content,
        frontmatter=frontmatter,
    )


def skill_list(ctx: ToolContext, params: SkillListInput) -> SkillListOutput:
    with _open_registry(ctx) as registry:
        records = registry.list_skills()
    items: list[SkillListItem] = []
    for record in records:
        if params.status == "active" and record.status is not RecordStatus.ACTIVE:
            continue
        if params.status == "retired" and record.status is not RecordStatus.RETIRED:
            continue
        current = record.release.current
        items.append(
            SkillListItem(
                name=record.name,
                status=record.status.value,
                version=None if current is None else current.version,
                description=record.description,
            )
        )
    return SkillListOutput(root=tuple(items))


def skill_show(ctx: ToolContext, params: SkillShowInput) -> SkillShowOutput:
    with _open_registry(ctx) as registry:
        record = registry.get_skill(params.name)
    if record is None:
        raise ToolError(f"skill {params.name!r} is not registered")
    return SkillShowOutput(root=record.model_dump(mode="json"))


def _sort_usage(
    report: UsageReport, sort: str, top: int | None
) -> UsageReport:
    rows = report.skills
    if sort == "name":
        ordered = tuple(sorted(rows, key=lambda item: item.skill))
    elif sort == "search_bias":
        ordered = tuple(
            sorted(
                rows,
                key=lambda item: (
                    item.search_bias is None,
                    -(item.search_bias or 0.0),
                    item.skill,
                ),
            )
        )
    elif sort == "usage_score":
        ordered = tuple(
            sorted(rows, key=lambda item: (-item.usage_score, item.skill))
        )
    elif sort == "search_priority":
        ordered = tuple(
            sorted(rows, key=lambda item: (-item.search_priority, item.skill))
        )
    else:
        ordered = tuple(
            sorted(rows, key=lambda item: (-item.calls, item.skill))
        )
    if top is not None:
        ordered = ordered[:top]
    return report.model_copy(update={"skills": ordered})


def skill_usage_report(
    ctx: ToolContext, params: SkillUsageReportInput
) -> SkillUsageReportOutput:
    try:
        since = parse_since(params.since)
    except LifecycleError as exc:
        raise ToolError(str(exc)) from exc
    report = build_usage_report(
        skills_root=ctx.skills_root,
        event_log=ctx.event_log,
        shared_ledger=ctx.shared_ledger,
        since=since,
        local_only=params.local_only,
    )
    ordered = _sort_usage(report, params.sort, params.top)
    if not params.missing:
        ordered = ordered.model_copy(update={"missing_skills": ()})
    return SkillUsageReportOutput(root=ordered)


def skill_events_summary(
    ctx: ToolContext, params: SkillEventsSummaryInput
) -> SkillEventsSummaryOutput:
    try:
        since = parse_since(params.since)
    except LifecycleError as exc:
        raise ToolError(str(exc)) from exc
    summary = summarize_events(
        _read_only_events(ctx, since=since)
    )
    return SkillEventsSummaryOutput(root=summary)


def skill_events_list(
    ctx: ToolContext, params: SkillEventsListInput
) -> SkillEventsListOutput:
    try:
        since = parse_since(params.since)
    except LifecycleError as exc:
        raise ToolError(str(exc)) from exc
    events = _read_only_events(
        ctx,
        skill=params.skill,
        event=params.event,
        since=since,
    )
    return SkillEventsListOutput(root=events[-params.limit :])


def _discovered_output(skill: DiscoveredSkill) -> DiscoveredSkillOutput:
    return DiscoveredSkillOutput(
        name=skill.name,
        path=skill.path,
        location=skill.location,
        kind=skill.kind,
        valid=skill.valid,
        management=skill.management,
        released_version=skill.released_version,
        pending_versions=skill.pending_versions,
        description=skill.description,
        content_hash=skill.content_hash,
        target=skill.target,
        error=skill.error,
    )


def skill_discover(
    ctx: ToolContext, params: SkillDiscoverInput
) -> SkillDiscoverOutput:
    del params
    try:
        report = discover_skills(
            skills_root=ctx.skills_root,
            database=ctx.database,
        )
    except LifecycleError as exc:
        raise ToolError(str(exc)) from exc
    return SkillDiscoverOutput(
        skills_root=report.skills_root,
        database=report.database,
        roots=report.roots,
        skills=tuple(_discovered_output(item) for item in report.skills),
        duplicate_names=report.duplicate_names,
        counts=dict(report.counts),
    )


def _finding_output(finding: AuditFinding) -> AuditFindingOutput:
    return AuditFindingOutput(
        severity=finding.severity,
        code=finding.code,
        message=finding.message,
        asset=finding.asset,
        path=finding.path,
    )


def skill_audit(ctx: ToolContext, params: SkillAuditInput) -> SkillAuditOutput:
    report = build_audit_report(
        skills_root=ctx.skills_root,
        database=ctx.database,
        repo=ctx.repo,
        event_log=ctx.event_log,
    )
    ok = report.errors == 0 and not (params.strict and report.warnings > 0)
    return SkillAuditOutput(
        ok=ok,
        errors=report.errors,
        warnings=report.warnings,
        findings=tuple(_finding_output(item) for item in report.findings),
    )


def _root_output(report: AgentRootReport) -> AgentRootReportOutput:
    return AgentRootReportOutput(
        name=report.name,
        path=report.path,
        exists=report.exists,
        linked=report.linked,
        missing=report.missing,
        stale=report.stale,
        conflicts=report.conflicts,
        unmanaged=report.unmanaged,
        created=report.created,
        replaced=report.replaced,
        removed=report.removed,
        errors=report.errors,
    )


def skill_agents_status(
    ctx: ToolContext, params: SkillAgentsStatusInput
) -> SkillAgentsStatusOutput:
    del params
    try:
        report = plan_agent_roots(
            skills_root=ctx.skills_root,
            database=ctx.database,
        )
    except LifecycleError as exc:
        raise ToolError(str(exc)) from exc
    return SkillAgentsStatusOutput(
        root=tuple(_root_output(item) for item in report.roots)
    )


def skill_propose_candidate(
    ctx: ToolContext, params: SkillProposeCandidateInput
) -> SkillProposeCandidateOutput:
    files = _normalize_proposal_files(params.name, params.files)
    validation: Mapping[str, Any]
    result = parse_skill_bundle(files)
    if result.skill is None:
        raise ToolError(
            "skill bundle is invalid:\n" + result.report.format(),
            findings=result.report.issues,
        )
    if result.skill.name != params.name:
        raise ToolError(
            f"bundle defines skill {result.skill.name!r}, "
            f"not {params.name!r}",
            findings=result.report.issues,
        )
    validation = result.report.model_dump(mode="json")
    proposed_by = (
        f"mcp:{ctx.client_name}"
        if ctx.client_name
        else params.proposed_by
    )
    with _open_platform(ctx) as (store, registry):
        service = SkillService(store, registry)
        try:
            imported = service.import_skill(
                files,
                version=params.version,
                message=(
                    f"mcp proposal {params.name}@{params.version}: "
                    f"{params.rationale}"
                ),
                proposed_by=proposed_by,
                origin=RevisionOrigin.HUMAN,
            )
        except (LifecycleError, ValidationError) as exc:
            raise ToolError(str(exc)) from exc
    _emit_required(
        ctx,
        EventKind.SKILL_IMPORTED,
        skill=imported.record.name,
        source="mcp",
        detail=f"import {imported.record.name}@{params.version}",
        data={
            "asset_kind": "skill",
            "version": params.version,
            "status": imported.status,
            "commit_sha": imported.content_ref.commit_sha,
            "origin": imported.candidate.origin.value,
        },
    )
    return SkillProposeCandidateOutput(
        status="pending",
        name=imported.record.name,
        version=imported.candidate.version,
        validation=validation,
    )


def _normalize_proposal_files(
    name: str, files: Mapping[str, str]
) -> dict[str, str]:
    for path in files:
        _validate_proposal_path(path)
    if any(path.startswith("skills/") for path in files):
        return dict(files)
    normalized: dict[str, str] = {}
    for path, text in files.items():
        normalized[f"skills/{name}/{path}"] = text
    return normalized


def _validate_proposal_path(path: str) -> None:
    if (
        not path
        or path.startswith("/")
        or "\\" in path
        or "\x00" in path
        or any(part in ("", ".", "..") for part in path.split("/"))
    ):
        raise ToolError(f"invalid proposed file path {path!r}")


def skill_pending_list(
    ctx: ToolContext, params: SkillPendingListInput
) -> SkillPendingListOutput:
    with _open_registry(ctx) as registry:
        skill_records = registry.list_skills()
        workflow_records = registry.list_workflows()
    items: list[SkillPendingItem] = []
    if params.kind in (None, "skill"):
        items.extend(_pending_items(skill_records, params.name))
    if params.kind in (None, "workflow"):
        items.extend(_pending_items(workflow_records, params.name))
    items.sort(key=lambda item: (item.name, item.version))
    return SkillPendingListOutput(root=tuple(items))


def _pending_items(
    records: Sequence[SkillRecord | WorkflowRecord],
    name: str | None,
) -> list[SkillPendingItem]:
    items: list[SkillPendingItem] = []
    for record in records:
        if name is not None and record.name != name:
            continue
        rejected = {
            rejection.version for rejection in record.release.rejections
        }
        for candidate in record.candidates:
            if candidate.version in rejected:
                continue
            items.append(
                SkillPendingItem(
                    name=record.name,
                    version=candidate.version,
                    origin=candidate.origin.value,
                    proposed_by=candidate.proposed_by,
                    created_at=candidate.created_at,
                )
            )
    return items


def _resolve_task_set(ctx: ToolContext, raw: str | None) -> TaskSet | None:
    if raw is None:
        return None
    root = ctx.skills_root.expanduser().resolve()
    allowed_roots = (
        root,
        *(path.expanduser().resolve() for path in ctx.task_set_roots),
    )
    candidate = Path(raw).expanduser()
    resolved: Path | None
    if candidate.is_absolute():
        resolved = candidate.resolve()
    else:
        resolved_candidates = [
            Path.cwd() / candidate,
            *(allowed / candidate for allowed in allowed_roots),
        ]
        resolved = next(
            (
                item.resolve()
                for item in resolved_candidates
                if any(
                    item.resolve().is_relative_to(allowed)
                    for allowed in allowed_roots
                )
            ),
            None,
        )
    if resolved is None:
        raise ToolError(
            f"task_set {raw!r} must be inside an allowed task-set root"
        )
    if not any(
        resolved.is_relative_to(allowed) for allowed in allowed_roots
    ):
        raise ToolError(
            f"task_set {raw!r} must be inside an allowed task-set root"
        )
    try:
        return load_task_set(resolved)
    except LifecycleError as exc:
        raise ToolError(str(exc)) from exc


def _optimizer_command(
    ctx: ToolContext, component: str
) -> tuple[str, ...]:
    if not ctx.optimizer_commands:
        raise ToolError("no optimizer command was configured")
    if len(ctx.optimizer_commands) == 1:
        return ctx.optimizer_commands[0]
    index = 0 if component == "skill-opt" else 1
    return ctx.optimizer_commands[index]


def _usage_for(ctx: ToolContext, name: str) -> SkillUsageStats | None:
    report = build_usage_report(
        skills_root=ctx.skills_root,
        event_log=ctx.event_log,
        shared_ledger=ctx.shared_ledger,
    )
    return next((item for item in report.skills if item.skill == name), None)


def _optimizer_proposed_event(
    ctx: ToolContext,
    *,
    kind: str,
    experiment: EvolutionExperiment,
    optimizer_id: str,
) -> None:
    if experiment.candidate_version is None or experiment.asset_name is None:
        return
    _emit_required(
        ctx,
        EventKind.OPTIMIZER_PROPOSED,
        skill=experiment.asset_name,
        source="mcp",
        detail=(
            f"optimizer {optimizer_id} proposed "
            f"{experiment.asset_name}@{experiment.candidate_version}"
        ),
        data={
            "asset_kind": kind,
            "version": experiment.candidate_version,
            "base_version": experiment.base_version,
            "optimizer_id": optimizer_id,
            "status": "pending",
        },
    )


def skill_optimize(
    ctx: ToolContext, params: SkillOptimizeInput
) -> SkillOptimizeOutput:
    command = _optimizer_command(ctx, params.component)
    optimizer = SubprocessOptimizer(
        command,
        optimizer_id=params.component,
        timeout_seconds=ctx.optimizer_timeout,
    )
    task_set = _resolve_task_set(ctx, params.task_set)
    usage = (
        _usage_for(ctx, params.name)
        if params.kind == "skill"
        else None
    )
    component = AgentOptComponent(params.component)
    ctx.experiments_db.parent.mkdir(parents=True, exist_ok=True)
    with (
        _open_platform(ctx) as (store, registry),
        SqliteExperimentStore(ctx.experiments_db) as experiments,
    ):
        orchestrator = EvolutionOrchestrator(store, registry, experiments)
        if params.kind == "skill":
            experiment = orchestrator.optimize_skill(
                params.name,
                optimizer,
                component=component,
                task_set=task_set,
                usage=usage,
                feedback=params.feedback,
                metadata=params.metadata,
            )
        else:
            experiment = orchestrator.optimize_workflow(
                params.name,
                optimizer,
                component=component,
                task_set=task_set,
                feedback=params.feedback,
                metadata=params.metadata,
            )
    _optimizer_proposed_event(
        ctx,
        kind=params.kind,
        experiment=experiment,
        optimizer_id=optimizer.optimizer_id,
    )
    return SkillOptimizeOutput(
        experiment_id=experiment.experiment_id,
        status=experiment.status.value,
        asset_name=experiment.asset_name,
        candidate_version=experiment.candidate_version,
        summary=experiment.summary,
    )


class ToolDefinition:
    """One registered tool with its pydantic contracts and handler."""

    def __init__(
        self,
        *,
        name: str,
        description: str,
        input_model: type[BaseModel],
        output_model: type[BaseModel],
        read_only: bool,
        destructive: bool,
        handler: Callable[[ToolContext, Any], BaseModel],
    ) -> None:
        self.name = name
        self.description = description
        self.input_model = input_model
        self.output_model = output_model
        self.read_only = read_only
        self.destructive = destructive
        self.handler = handler

    def input_schema(self) -> dict[str, Any]:
        return self.input_model.model_json_schema()

    def annotations(self) -> dict[str, Any]:
        return {
            "readOnlyHint": self.read_only,
            "destructiveHint": self.destructive,
        }

    def mcp_definition(self) -> dict[str, Any]:
        definition: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema(),
            "annotations": self.annotations(),
        }
        output_schema = self.output_model.model_json_schema()
        if output_schema.get("type") == "object":
            definition["outputSchema"] = output_schema
        return definition


def _tool(
    name: str,
    description: str,
    input_model: type[BaseModel],
    output_model: type[BaseModel],
    handler: Callable[[ToolContext, Any], BaseModel],
    *,
    read_only: bool,
) -> ToolDefinition:
    return ToolDefinition(
        name=name,
        description=description,
        input_model=input_model,
        output_model=output_model,
        read_only=read_only,
        destructive=False,
        handler=handler,
    )


def _readonly_definitions() -> tuple[ToolDefinition, ...]:
    return (
        _tool(
            "skill_search",
            "Search installed skills with BM25 ranking.",
            SkillSearchInput,
            SkillSearchOutput,
            skill_search,
            read_only=True,
        ),
        _tool(
            "skill_read",
            "Read one file from an installed skill directory.",
            SkillReadInput,
            SkillReadOutput,
            skill_read,
            read_only=True,
        ),
        _tool(
            "skill_list",
            "List registered skills with status and released version.",
            SkillListInput,
            SkillListOutput,
            skill_list,
            read_only=True,
        ),
        _tool(
            "skill_show",
            "Show the full registry record for one skill.",
            SkillShowInput,
            SkillShowOutput,
            skill_show,
            read_only=True,
        ),
        _tool(
            "skill_usage_report",
            "Report merged skill usage and search-bias signals.",
            SkillUsageReportInput,
            SkillUsageReportOutput,
            skill_usage_report,
            read_only=True,
        ),
        _tool(
            "skill_events_summary",
            "Summarize lifecycle ledger events.",
            SkillEventsSummaryInput,
            SkillEventsSummaryOutput,
            skill_events_summary,
            read_only=True,
        ),
        _tool(
            "skill_events_list",
            "List recent lifecycle ledger events with filters.",
            SkillEventsListInput,
            SkillEventsListOutput,
            skill_events_list,
            read_only=True,
        ),
        _tool(
            "skill_discover",
            "Discover managed, linked, unmanaged, and broken skills.",
            SkillDiscoverInput,
            SkillDiscoverOutput,
            skill_discover,
            read_only=True,
        ),
        _tool(
            "skill_audit",
            "Audit skills, releases, links, hook, and event ledger.",
            SkillAuditInput,
            SkillAuditOutput,
            skill_audit,
            read_only=True,
        ),
        _tool(
            "skill_agents_status",
            "Inspect agent skill-root link state.",
            SkillAgentsStatusInput,
            SkillAgentsStatusOutput,
            skill_agents_status,
            read_only=True,
        ),
    )


def _write_definitions(ctx: ToolContext) -> tuple[ToolDefinition, ...]:
    tools: list[ToolDefinition] = []
    if ctx.enable_propose:
        tools.extend(
            (
                _tool(
                    "skill_propose_candidate",
                    "Validate and stage a pending skill candidate (never publishes).",
                    SkillProposeCandidateInput,
                    SkillProposeCandidateOutput,
                    skill_propose_candidate,
                    read_only=False,
                ),
                _tool(
                    "skill_pending_list",
                    "List pending skill and workflow candidates awaiting review.",
                    SkillPendingListInput,
                    SkillPendingListOutput,
                    skill_pending_list,
                    read_only=True,
                ),
            )
        )
    if ctx.optimizer_commands:
        tools.append(
            _tool(
                "skill_optimize",
                "Run a configured optimizer wrapper and stage a pending candidate.",
                SkillOptimizeInput,
                SkillOptimizeOutput,
                skill_optimize,
                read_only=False,
            )
        )
    return tuple(tools)


class ToolSurface:
    """Registered tool set plus MCP resource helpers for one context."""

    def __init__(self, ctx: ToolContext) -> None:
        self.ctx = ctx
        definitions = (*_readonly_definitions(), *_write_definitions(ctx))
        self._tools: dict[str, ToolDefinition] = {
            definition.name: definition for definition in definitions
        }

    def definitions(self) -> tuple[ToolDefinition, ...]:
        return tuple(self._tools.values())

    def get(self, name: str) -> ToolDefinition | None:
        return self._tools.get(name)

    def call(self, name: str, arguments: Mapping[str, Any]) -> Any:
        definition = self._tools.get(name)
        if definition is None:
            raise KeyError(name)
        params = definition.input_model.model_validate(dict(arguments))
        return definition.handler(self.ctx, params)

    def resources(self) -> tuple[dict[str, Any], ...]:
        with _open_registry(self.ctx) as registry:
            records = registry.list_skills()
        root = self.ctx.skills_root.expanduser().resolve()
        resources: list[dict[str, Any]] = []
        for record in records:
            if record.status is not RecordStatus.ACTIVE:
                continue
            if record.release.current is None:
                continue
            skill_md = root / record.name / "SKILL.md"
            if not skill_md.is_file():
                continue
            try:
                document = parse_skill_markdown(
                    read_utf8_bounded(
                        skill_md,
                        label=f"skill {record.name}/SKILL.md",
                    ),
                    allow_extensions=True,
                )
            except (FileBoundaryError, LifecycleError, ValidationError):
                continue
            resources.append(
                {
                    "uri": f"skill://{record.name}",
                    "name": document.frontmatter.name,
                    "description": document.frontmatter.description,
                    "mimeType": "text/markdown",
                }
            )
        return tuple(resources)

    def resource_templates(self) -> tuple[dict[str, Any], ...]:
        return (
            {
                "uriTemplate": "skill://{name}",
                "name": "skill",
                "description": "The SKILL.md document of an installed skill.",
                "mimeType": "text/markdown",
            },
            {
                "uriTemplate": "skill://{name}/{path}",
                "name": "skill-file",
                "description": "A text file inside an installed skill directory.",
                "mimeType": "text/plain",
            },
        )

    def read_resource(self, uri: str) -> ResourceReadOutput:
        try:
            parsed = urlsplit(uri)
        except ValueError as exc:
            raise ToolError(f"unsupported resource URI {uri!r}") from exc
        if parsed.scheme != "skill" or not parsed.netloc:
            raise ToolError(f"unsupported resource URI {uri!r}")
        if parsed.query or parsed.fragment:
            raise ToolError(f"unsupported resource URI {uri!r}")
        name = unquote(parsed.netloc)
        relative = unquote(parsed.path.lstrip("/")) or "SKILL.md"
        relative, content, _frontmatter = _read_skill_file(
            self.ctx, name, relative
        )
        _emit_soft(
            self.ctx,
            EventKind.SKILL_READ,
            skill=name,
            source="mcp-resource",
            detail=uri,
        )
        mime = (
            "text/markdown"
            if relative.endswith(".md")
            else "text/plain"
        )
        return ResourceReadOutput(
            contents=(
                ResourceContent(uri=uri, mimeType=mime, text=content),
            )
        )


def build_surface(ctx: ToolContext) -> ToolSurface:
    """Create the tool surface for a server context."""
    return ToolSurface(ctx)
