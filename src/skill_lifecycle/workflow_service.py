"""Application service: import, decide, and roll back workflow releases."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

from skill_lifecycle.domain.errors import DecisionMismatchError, LifecycleError
from skill_lifecycle.domain.revision import (
    ApprovalDecision,
    AssetKind,
    CandidateRevision,
    PromotionResult,
    PromotionStatus,
    ReleaseState,
    RevisionOrigin,
    ValidationOutcome,
    promote,
    rollback,
    version_conflict_reason,
)
from skill_lifecycle.domain.types import (
    ContentRef,
    SemVer,
    SkillName,
    validate_semver,
)
from skill_lifecycle.domain.workflow import WorkflowDefinition
from skill_lifecycle.ports import ContentStore, MetadataRegistry
from skill_lifecycle.spec.workflow import parse_workflow_bundle
from skill_lifecycle.storage.records import WorkflowRecord


class WorkflowServiceError(LifecycleError):
    """The service rejected a workflow operation based on registry state."""


class WorkflowNotFoundError(WorkflowServiceError):
    """No workflow is registered under this name."""


class WorkflowCandidateNotFoundError(WorkflowServiceError):
    """No pending candidate exists for this workflow version."""


class WorkflowConflictError(WorkflowServiceError):
    """The requested version conflicts with released or pending revisions."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class WorkflowImportResult:
    """Outcome of committing one imported workflow revision."""

    record: WorkflowRecord
    content_ref: ContentRef
    candidate: CandidateRevision
    promotion: PromotionResult | None

    @property
    def status(self) -> str:
        return "pending" if self.promotion is None else self.promotion.status.value


def _validate_workflow_approval(
    approval: ApprovalDecision | None,
    *,
    name: SkillName,
    version: SemVer,
) -> None:
    if approval is not None and (
        approval.asset_kind is not AssetKind.WORKFLOW
        or approval.asset_name != name
        or approval.version != version
    ):
        raise DecisionMismatchError(
            f"approval targets {approval.asset_kind.value}/{approval.asset_name}"
            f"@{approval.version}, not workflow/{name}@{version}"
        )


def _initial_workflow_description(
    definition: WorkflowDefinition, existing: WorkflowRecord | None
) -> str:
    if existing is not None and existing.release.current is not None:
        return existing.description
    return definition.description


def _workflow_import_decision(
    *,
    release: ReleaseState,
    candidate: CandidateRevision,
    approval: ApprovalDecision | None,
    definition: WorkflowDefinition,
    existing: WorkflowRecord | None,
    base_candidates: tuple[CandidateRevision, ...],
) -> tuple[
    ReleaseState,
    tuple[CandidateRevision, ...],
    str,
    PromotionResult | None,
]:
    description = _initial_workflow_description(definition, existing)
    if approval is None:
        return (
            release,
            (*base_candidates, candidate),
            description,
            None,
        )
    promotion = promote(release, candidate, approval)
    if promotion.status is PromotionStatus.PROMOTED:
        return (
            promotion.state,
            base_candidates,
            definition.description,
            promotion,
        )
    return (
        promotion.state,
        (*base_candidates, candidate),
        description,
        promotion,
    )


def _workflow_existing_release(
    existing: WorkflowRecord | None,
    name: SkillName,
) -> ReleaseState:
    if existing is not None:
        return existing.release
    return ReleaseState(asset_kind=AssetKind.WORKFLOW, asset_name=name)


def _workflow_parent_version(release: ReleaseState) -> SemVer | None:
    current = release.current
    if current is None:
        return None
    return current.version


def _workflow_import_message(
    name: SkillName,
    version: SemVer,
    message: str | None,
) -> str:
    return message or f"import workflow {name} {version}"


def _workflow_base_candidates(
    existing: WorkflowRecord | None,
) -> tuple[CandidateRevision, ...]:
    if existing is None:
        return ()
    return existing.candidates


def _workflow_created_at(
    existing: WorkflowRecord | None,
    now: datetime,
) -> datetime:
    if existing is None:
        return now
    return existing.created_at


class WorkflowService:
    """Coordinates workflow validation, Git content, and registry metadata."""

    def __init__(
        self,
        content_store: ContentStore,
        registry: MetadataRegistry,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._content = content_store
        self._registry = registry
        self._clock = clock or _utc_now

    def import_workflow(
        self,
        files: Mapping[str, str | bytes],
        *,
        version: SemVer,
        message: str | None = None,
        approval: ApprovalDecision | None = None,
        proposed_by: str = "human",
        origin: RevisionOrigin = RevisionOrigin.HUMAN,
    ) -> WorkflowImportResult:
        """Validate a workflow bundle, commit it, and record a candidate."""
        definition = parse_workflow_bundle(files)
        name = definition.name
        validate_semver(version)
        now = self._clock()

        _validate_workflow_approval(approval, name=name, version=version)
        existing = self._registry.get_workflow(name)
        release = _workflow_existing_release(existing, name)
        self._check_version_available(release, existing, version)

        parent = _workflow_parent_version(release)
        content_ref = self._content.commit_revision(
            asset_kind=AssetKind.WORKFLOW,
            asset_name=name,
            version=version,
            files=_asset_files(files, name),
            message=_workflow_import_message(name, version, message),
        )
        candidate = CandidateRevision(
            asset_kind=AssetKind.WORKFLOW,
            asset_name=name,
            version=version,
            parent_version=parent,
            content_ref=content_ref,
            origin=origin,
            proposed_by=proposed_by,
            created_at=now,
        )

        base_candidates = _workflow_base_candidates(existing)
        created_at = _workflow_created_at(existing, now)
        release_state, candidates, description, promotion = (
            _workflow_import_decision(
                release=release,
                candidate=candidate,
                approval=approval,
                definition=definition,
                existing=existing,
                base_candidates=base_candidates,
            )
        )
        record = WorkflowRecord(
            name=name,
            description=description,
            release=release_state,
            candidates=candidates,
            created_at=created_at,
            updated_at=now,
        )
        self._registry.save_workflow(record)
        return WorkflowImportResult(
            record=record,
            content_ref=content_ref,
            candidate=candidate,
            promotion=promotion,
        )

    def decide_workflow(
        self,
        name: SkillName,
        version: SemVer,
        *,
        reviewer: str,
        replay: ValidationOutcome = ValidationOutcome.PASSED,
        approval: ValidationOutcome = ValidationOutcome.PASSED,
        rationale: str | None = None,
    ) -> WorkflowRecord:
        """Record a decision for a pending candidate and promote it if granted."""
        record = self.get_workflow(name)
        candidate = next(
            (item for item in record.candidates if item.version == version), None
        )
        if candidate is None:
            raise WorkflowCandidateNotFoundError(
                f"{name!r} has no pending candidate at {version!r}"
            )
        now = self._clock()
        decision = ApprovalDecision(
            asset_kind=AssetKind.WORKFLOW,
            asset_name=record.name,
            version=version,
            replay=replay,
            approval=approval,
            reviewer=reviewer,
            decided_at=now,
            rationale=rationale,
        )
        promotion = promote(record.release, candidate, decision)
        if promotion.status is PromotionStatus.PROMOTED:
            description = self._definition(candidate.content_ref).description
            updated = record.model_copy(
                update={
                    "description": description,
                    "release": promotion.state,
                    "candidates": tuple(
                        item
                        for item in record.candidates
                        if item.version != version
                    ),
                    "updated_at": now,
                }
            )
        else:
            updated = record.model_copy(
                update={"release": promotion.state, "updated_at": now}
            )
        self._registry.save_workflow(updated)
        return updated

    def rollback_workflow(
        self,
        name: SkillName,
        target_version: SemVer,
        *,
        reviewer: str,
        reason: str | None = None,
    ) -> WorkflowRecord:
        """Move the release pointer to an existing version and refresh metadata."""
        record = self.get_workflow(name)
        now = self._clock()
        state = rollback(
            record.release,
            target_version,
            reviewer=reviewer,
            at=now,
            reason=reason,
        )
        current = state.current
        if current is None:
            raise WorkflowServiceError(f"{name!r} has no release after rollback")
        description = self._definition(current.content_ref).description
        updated = record.model_copy(
            update={
                "description": description,
                "release": state,
                "updated_at": now,
            }
        )
        self._registry.save_workflow(updated)
        return updated

    def get_workflow(self, name: SkillName) -> WorkflowRecord:
        record = self._registry.get_workflow(name)
        if record is None:
            raise WorkflowNotFoundError(f"workflow {name!r} is not registered")
        return record

    def list_workflows(self) -> tuple[WorkflowRecord, ...]:
        return self._registry.list_workflows()

    def _check_version_available(
        self,
        release: ReleaseState,
        existing: WorkflowRecord | None,
        version: SemVer,
    ) -> None:
        pending_versions = (
            (candidate.version for candidate in existing.candidates)
            if existing is not None
            else ()
        )
        reason = version_conflict_reason(
            release, version, pending_versions=pending_versions
        )
        if reason is not None:
            raise WorkflowConflictError(reason)

    def _definition(self, ref: ContentRef) -> WorkflowDefinition:
        files = self._content.read_revision(ref)
        return parse_workflow_bundle(files)


def _asset_files(
    files: Mapping[str, str | bytes], name: str
) -> dict[str, str | bytes]:
    prefix = f"workflows/{name}"
    return {
        path: content
        for path, content in files.items()
        if path == prefix or path.startswith(f"{prefix}/")
    }
