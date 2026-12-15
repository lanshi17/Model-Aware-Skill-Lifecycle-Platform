"""Application service: import, decide, and roll back skill releases."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

from skill_lifecycle.domain.errors import DecisionMismatchError, LifecycleError
from skill_lifecycle.domain.operation import Provenance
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
from skill_lifecycle.ports import ContentStore, MetadataRegistry
from skill_lifecycle.spec.bundle import build_skill_definition, parse_skill_bundle
from skill_lifecycle.spec.skill_md import SkillFrontmatter
from skill_lifecycle.storage.records import RecordStatus, SkillRecord


class SkillServiceError(LifecycleError):
    """The service rejected an operation based on registry state."""


class SkillNotFoundError(SkillServiceError):
    """No skill is registered under this name."""


class CandidateNotFoundError(SkillServiceError):
    """No pending candidate exists for this skill version."""


class SkillConflictError(SkillServiceError):
    """The requested version conflicts with released or pending revisions."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class ImportResult:
    """Outcome of committing one imported skill revision."""

    record: SkillRecord
    content_ref: ContentRef
    candidate: CandidateRevision
    promotion: PromotionResult | None

    @property
    def status(self) -> str:
        return "pending" if self.promotion is None else self.promotion.status.value


class SkillService:
    """Coordinates bundle validation, Git content, and registry metadata."""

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

    def import_skill(
        self,
        files: Mapping[str, str | bytes],
        *,
        version: SemVer,
        message: str | None = None,
        approval: ApprovalDecision | None = None,
        proposed_by: str = "human",
        origin: RevisionOrigin = RevisionOrigin.HUMAN,
        dependencies: tuple[SkillName, ...] | None = None,
        provenance: Provenance | None = None,
        allow_extensions: bool = False,
    ) -> ImportResult:
        """Validate a bundle, commit it, and record a candidate.

        Without an approval the revision stays pending. With a passing
        approval it is promoted in the same step; a failing approval records
        the rejection and leaves the released pointer unchanged.
        """
        bundle = parse_skill_bundle(files, allow_extensions=allow_extensions)
        skill = bundle.require_skill()
        definition = build_skill_definition(skill)
        name = definition.name
        validate_semver(version)
        now = self._clock()

        _validate_import_approval(approval, name=name, version=version)
        existing = self._registry.get_skill(name)
        release = (
            existing.release
            if existing is not None
            else ReleaseState(asset_kind=AssetKind.SKILL, asset_name=name)
        )
        self._check_version_available(release, existing, version)

        parent = release.current.version if release.current is not None else None
        content_ref = self._content.commit_revision(
            asset_kind=AssetKind.SKILL,
            asset_name=name,
            version=version,
            files=_asset_files(files, name),
            message=message or f"import {name} {version}",
        )
        candidate = CandidateRevision(
            asset_kind=AssetKind.SKILL,
            asset_name=name,
            version=version,
            parent_version=parent,
            content_ref=content_ref,
            origin=origin,
            proposed_by=proposed_by,
            created_at=now,
        )

        frontmatter = skill.document.frontmatter
        base_candidates = existing.candidates if existing is not None else ()
        release_state, candidates, summary, promotion = _import_decision(
            release=release,
            candidate=candidate,
            approval=approval,
            frontmatter=frontmatter,
            existing=existing,
            base_candidates=base_candidates,
        )
        record = self._make_record(
            name=name,
            summary=summary,
            dependencies=_record_dependencies(existing, dependencies),
            provenance=_record_provenance(existing, provenance),
            provenance_history=_import_history(existing, provenance),
            release=release_state,
            candidates=candidates,
            created_at=_record_created_at(existing, now),
            updated_at=now,
        )
        self._registry.save_skill(record)
        return ImportResult(
            record=record,
            content_ref=content_ref,
            candidate=candidate,
            promotion=promotion,
        )

    def decide_skill(
        self,
        name: SkillName,
        version: SemVer,
        *,
        reviewer: str,
        replay: ValidationOutcome = ValidationOutcome.PASSED,
        approval: ValidationOutcome = ValidationOutcome.PASSED,
        rationale: str | None = None,
    ) -> SkillRecord:
        """Record a decision for a pending candidate and promote it if granted."""
        record = self.get_skill(name)
        candidate = next(
            (item for item in record.candidates if item.version == version), None
        )
        if candidate is None:
            raise CandidateNotFoundError(
                f"{name!r} has no pending candidate at {version!r}"
            )
        now = self._clock()
        decision = ApprovalDecision(
            asset_kind=AssetKind.SKILL,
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
            summary = _summary(self._frontmatter(candidate.content_ref))
            updated = record.model_copy(
                update={
                    "description": summary.description,
                    "license": summary.license,
                    "compatibility": summary.compatibility,
                    "metadata": dict(summary.metadata),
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
        self._registry.save_skill(updated)
        return updated

    def rollback_skill(
        self,
        name: SkillName,
        target_version: SemVer,
        *,
        reviewer: str,
        reason: str | None = None,
    ) -> SkillRecord:
        """Move the release pointer to an existing version and refresh summary."""
        record = self.get_skill(name)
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
            raise SkillServiceError(f"{name!r} has no release after rollback")
        summary = _summary(self._frontmatter(current.content_ref))
        updated = record.model_copy(
            update={
                "description": summary.description,
                "license": summary.license,
                "compatibility": summary.compatibility,
                "metadata": dict(summary.metadata),
                "release": state,
                "updated_at": now,
            }
        )
        self._registry.save_skill(updated)
        return updated

    def get_skill(self, name: SkillName) -> SkillRecord:
        record = self._registry.get_skill(name)
        if record is None:
            raise SkillNotFoundError(f"skill {name!r} is not registered")
        return record

    def retire_skill(
        self,
        name: SkillName,
        *,
        superseded_by: SkillName | None = None,
    ) -> SkillRecord:
        """Mark a skill retired while keeping its release history intact."""
        record = self.get_skill(name)
        if record.status is RecordStatus.RETIRED:
            raise SkillServiceError(f"skill {name!r} is already retired")
        if superseded_by is not None:
            if superseded_by == name:
                raise SkillServiceError("a skill cannot supersede itself")
            target = self._registry.get_skill(superseded_by)
            if target is None or target.status is RecordStatus.RETIRED:
                raise SkillServiceError(
                    f"superseding skill {superseded_by!r} must be an active skill"
                )
        now = self._clock()
        updated = record.model_copy(
            update={
                "status": RecordStatus.RETIRED,
                "superseded_by": superseded_by,
                "retired_at": now,
                "updated_at": now,
            }
        )
        self._registry.save_skill(updated)
        return updated

    def list_skills(
        self, *, include_retired: bool = False
    ) -> tuple[SkillRecord, ...]:
        records = self._registry.list_skills()
        if include_retired:
            return records
        return tuple(
            record for record in records if record.status is RecordStatus.ACTIVE
        )

    def _check_version_available(
        self,
        release: ReleaseState,
        existing: SkillRecord | None,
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
            raise SkillConflictError(reason)

    def _frontmatter(self, ref: ContentRef) -> SkillFrontmatter:
        files = self._content.read_revision(ref)
        return (
            parse_skill_bundle(files, allow_extensions=True)
            .require_skill()
            .document.frontmatter
        )

    def _make_record(
        self,
        *,
        name: SkillName,
        summary: _Summary,
        dependencies: tuple[SkillName, ...],
        provenance: Provenance | None,
        provenance_history: tuple[Provenance, ...],
        release: ReleaseState,
        candidates: tuple[CandidateRevision, ...],
        created_at: datetime,
        updated_at: datetime,
    ) -> SkillRecord:
        return SkillRecord(
            name=name,
            description=summary.description,
            license=summary.license,
            compatibility=summary.compatibility,
            metadata=summary.metadata,
            dependencies=dependencies,
            provenance=provenance,
            provenance_history=provenance_history,
            release=release,
            candidates=candidates,
            created_at=created_at,
            updated_at=updated_at,
        )


@dataclass(frozen=True)
class _Summary:
    description: str
    license: str | None
    compatibility: str | None
    metadata: Mapping[str, str]


def _summary(frontmatter: SkillFrontmatter) -> _Summary:
    return _Summary(
        description=frontmatter.description,
        license=frontmatter.license,
        compatibility=frontmatter.compatibility,
        metadata=frontmatter.metadata,
    )


def _asset_files(
    files: Mapping[str, str | bytes], name: str
) -> dict[str, str | bytes]:
    prefix = f"skills/{name}"
    return {
        path: content
        for path, content in files.items()
        if path == prefix or path.startswith(f"{prefix}/")
    }


def _validate_import_approval(
    approval: ApprovalDecision | None,
    *,
    name: SkillName,
    version: SemVer,
) -> None:
    if approval is not None and (
        approval.asset_kind is not AssetKind.SKILL
        or approval.asset_name != name
        or approval.version != version
    ):
        raise DecisionMismatchError(
            f"approval targets {approval.asset_kind.value}/{approval.asset_name}"
            f"@{approval.version}, not skill/{name}@{version}"
        )


def _initial_summary(
    frontmatter: SkillFrontmatter, existing: SkillRecord | None
) -> _Summary:
    if existing is not None and existing.release.current is not None:
        return _Summary(
            description=existing.description,
            license=existing.license,
            compatibility=existing.compatibility,
            metadata=existing.metadata,
        )
    return _summary(frontmatter)


def _import_decision(
    *,
    release: ReleaseState,
    candidate: CandidateRevision,
    approval: ApprovalDecision | None,
    frontmatter: SkillFrontmatter,
    existing: SkillRecord | None,
    base_candidates: tuple[CandidateRevision, ...],
) -> tuple[
    ReleaseState,
    tuple[CandidateRevision, ...],
    _Summary,
    PromotionResult | None,
]:
    if approval is None:
        return (
            release,
            (*base_candidates, candidate),
            _initial_summary(frontmatter, existing),
            None,
        )
    promotion = promote(release, candidate, approval)
    if promotion.status is PromotionStatus.PROMOTED:
        return (
            promotion.state,
            base_candidates,
            _summary(frontmatter),
            promotion,
        )
    return (
        promotion.state,
        (*base_candidates, candidate),
        _initial_summary(frontmatter, existing),
        promotion,
    )


def _import_history(
    existing: SkillRecord | None, provenance: Provenance | None
) -> tuple[Provenance, ...]:
    base_history = existing.provenance_history if existing is not None else ()
    if provenance is None:
        return base_history
    return (*base_history, provenance)


def _record_dependencies(
    existing: SkillRecord | None, dependencies: tuple[SkillName, ...] | None
) -> tuple[SkillName, ...]:
    if dependencies is not None:
        return dependencies
    return existing.dependencies if existing is not None else ()


def _record_provenance(
    existing: SkillRecord | None, provenance: Provenance | None
) -> Provenance | None:
    if provenance is not None:
        return provenance
    return existing.provenance if existing is not None else None


def _record_created_at(existing: SkillRecord | None, now: datetime) -> datetime:
    if existing is not None:
        return existing.created_at
    return now
