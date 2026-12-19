"""Application service: import, decide, roll back, and read prompt assets."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

from skill_registry.domain.errors import DecisionMismatchError, LifecycleError
from skill_registry.domain.revision import (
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
from skill_registry.domain.types import ContentRef, SemVer, SkillName, validate_semver
from skill_registry.ports import ContentStore, MetadataRegistry
from skill_registry.spec.prompt import parse_prompt_bundle
from skill_registry.storage.records import PromptRecord


class PromptServiceError(LifecycleError):
    """The service rejected a prompt operation based on registry state."""


class PromptNotFoundError(PromptServiceError):
    """No prompt is registered under this name."""


class PromptCandidateNotFoundError(PromptServiceError):
    """No pending candidate exists for this prompt version."""


class PromptConflictError(PromptServiceError):
    """The requested version conflicts with released or pending revisions."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class PromptImportResult:
    """Outcome of committing one imported prompt revision."""

    record: PromptRecord
    content_ref: ContentRef
    candidate: CandidateRevision
    promotion: PromotionResult | None

    @property
    def status(self) -> str:
        return "pending" if self.promotion is None else self.promotion.status.value


def _validate_prompt_approval(
    approval: ApprovalDecision | None,
    *,
    name: SkillName,
    version: SemVer,
) -> None:
    if approval is not None and (
        approval.asset_kind is not AssetKind.PROMPT
        or approval.asset_name != name
        or approval.version != version
    ):
        raise DecisionMismatchError(
            f"approval targets {approval.asset_kind.value}/{approval.asset_name}"
            f"@{approval.version}, not prompt/{name}@{version}"
        )


def _prompt_import_decision(
    *,
    release: ReleaseState,
    candidate: CandidateRevision,
    approval: ApprovalDecision | None,
    existing: PromptRecord | None,
) -> tuple[ReleaseState, tuple[CandidateRevision, ...], PromotionResult | None]:
    candidates = existing.candidates if existing is not None else ()
    if approval is None:
        return release, (*candidates, candidate), None
    promotion = promote(release, candidate, approval)
    if promotion.status is PromotionStatus.PROMOTED:
        return promotion.state, candidates, promotion
    return promotion.state, (*candidates, candidate), promotion


def _prompt_existing_release(
    existing: PromptRecord | None, name: SkillName
) -> ReleaseState:
    if existing is not None:
        return existing.release
    return ReleaseState(asset_kind=AssetKind.PROMPT, asset_name=name)


def _prompt_parent_version(release: ReleaseState) -> SemVer | None:
    current = release.current
    return None if current is None else current.version


def _prompt_created_at(existing: PromptRecord | None, now: datetime) -> datetime:
    return now if existing is None else existing.created_at


def _prompt_asset_files(
    files: Mapping[str, str | bytes], name: str
) -> dict[str, str | bytes]:
    prefix = f"prompts/{name}"
    return {
        path: content
        for path, content in files.items()
        if path == prefix or path.startswith(f"{prefix}/")
    }


class PromptService:
    """Coordinates prompt validation, Git content, and registry metadata."""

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

    def import_prompt(
        self,
        files: Mapping[str, str | bytes],
        *,
        version: SemVer,
        message: str | None = None,
        approval: ApprovalDecision | None = None,
        proposed_by: str = "human",
        origin: RevisionOrigin = RevisionOrigin.HUMAN,
    ) -> PromptImportResult:
        """Validate a prompt bundle, commit it, and record a candidate."""
        definition = parse_prompt_bundle(files)
        name = definition.name
        validate_semver(version)
        now = self._clock()

        _validate_prompt_approval(approval, name=name, version=version)
        existing = self._registry.get_prompt(name)
        release = _prompt_existing_release(existing, name)
        self._check_version_available(release, existing, version)

        content_ref = self._content.commit_revision(
            asset_kind=AssetKind.PROMPT,
            asset_name=name,
            version=version,
            files=_prompt_asset_files(files, name),
            message=message or f"import prompt {name} {version}",
        )
        candidate = CandidateRevision(
            asset_kind=AssetKind.PROMPT,
            asset_name=name,
            version=version,
            parent_version=_prompt_parent_version(release),
            content_ref=content_ref,
            origin=origin,
            proposed_by=proposed_by,
            created_at=now,
        )
        release_state, candidates, promotion = _prompt_import_decision(
            release=release,
            candidate=candidate,
            approval=approval,
            existing=existing,
        )
        record = PromptRecord(
            name=name,
            release=release_state,
            candidates=candidates,
            created_at=_prompt_created_at(existing, now),
            updated_at=now,
        )
        self._registry.save_prompt(record)
        return PromptImportResult(
            record=record,
            content_ref=content_ref,
            candidate=candidate,
            promotion=promotion,
        )

    def decide_prompt(
        self,
        name: SkillName,
        version: SemVer,
        *,
        reviewer: str,
        replay: ValidationOutcome = ValidationOutcome.PASSED,
        approval: ValidationOutcome = ValidationOutcome.PASSED,
        rationale: str | None = None,
    ) -> PromptRecord:
        """Record a decision for a pending candidate and promote it if granted."""
        record = self.get_prompt(name)
        candidate = next(
            (item for item in record.candidates if item.version == version), None
        )
        if candidate is None:
            raise PromptCandidateNotFoundError(
                f"{name!r} has no pending candidate at {version!r}"
            )
        now = self._clock()
        decision = ApprovalDecision(
            asset_kind=AssetKind.PROMPT,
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
            updated = record.model_copy(
                update={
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
        self._registry.save_prompt(updated)
        return updated

    def rollback_prompt(
        self,
        name: SkillName,
        target_version: SemVer,
        *,
        reviewer: str,
        reason: str | None = None,
    ) -> PromptRecord:
        """Move the release pointer to an existing version."""
        record = self.get_prompt(name)
        now = self._clock()
        state = rollback(
            record.release,
            target_version,
            reviewer=reviewer,
            at=now,
            reason=reason,
        )
        if state.current is None:
            raise PromptServiceError(f"{name!r} has no release after rollback")
        updated = record.model_copy(update={"release": state, "updated_at": now})
        self._registry.save_prompt(updated)
        return updated

    def get_prompt(self, name: SkillName) -> PromptRecord:
        record = self._registry.get_prompt(name)
        if record is None:
            raise PromptNotFoundError(f"prompt {name!r} is not registered")
        return record

    def list_prompts(self) -> tuple[PromptRecord, ...]:
        return self._registry.list_prompts()

    def read_prompt_files(
        self, name: SkillName, version: SemVer | None = None
    ) -> tuple[SemVer, dict[str, str]]:
        """Read one released prompt bundle as UTF-8 files relative to its root."""
        record = self.get_prompt(name)
        revision = record.release.current
        if version is not None:
            revision = next(
                (item for item in record.release.history if item.version == version),
                None,
            )
        if revision is None:
            raise PromptServiceError(
                f"prompt {name!r} has no released version"
                + ("" if version is None else f" {version!r}")
            )
        files = self._content.read_revision(revision.content_ref)
        prefix = f"prompts/{record.name}/"
        output: dict[str, str] = {}
        for path, data in sorted(files.items()):
            relative = path[len(prefix) :] if path.startswith(prefix) else path
            try:
                output[relative] = (
                    data if isinstance(data, str) else data.decode("utf-8")
                )
            except UnicodeDecodeError as exc:
                raise PromptServiceError(
                    f"prompt file {path!r} is not valid UTF-8"
                ) from exc
        return revision.version, output

    def _check_version_available(
        self,
        release: ReleaseState,
        existing: PromptRecord | None,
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
            raise PromptConflictError(reason)
