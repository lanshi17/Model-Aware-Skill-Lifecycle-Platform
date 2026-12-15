"""Stage validated optimizer proposals as pending asset candidates."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from skill_lifecycle.domain.model import ModelProfile
from skill_lifecycle.domain.revision import AssetKind, RevisionOrigin
from skill_lifecycle.domain.types import ContentRef, SemVer, SkillName
from skill_lifecycle.execution.models import TaskSet
from skill_lifecycle.optimization.adapter import OptimizationError, Optimizer
from skill_lifecycle.optimization.models import (
    OptimizationProposal,
    OptimizerRequest,
)
from skill_lifecycle.ports import ContentStore, MetadataRegistry
from skill_lifecycle.service import ImportResult, SkillService
from skill_lifecycle.usage import SkillUsageStats
from skill_lifecycle.workflow_service import WorkflowImportResult, WorkflowService


@dataclass(frozen=True)
class SkillOptimizationOutcome:
    """A skill proposal staged as a pending candidate."""

    proposal: OptimizationProposal
    import_result: ImportResult


@dataclass(frozen=True)
class WorkflowOptimizationOutcome:
    """A workflow proposal staged as a pending candidate."""

    proposal: OptimizationProposal
    import_result: WorkflowImportResult


class OptimizationService:
    """Builds requests from released content and stages pending proposals.

    Optimizers only propose complete replacement bundles. Every proposal is
    validated and committed as a pending candidate with ``origin=optimizer``;
    release pointers advance only through the normal decision workflow.
    """

    def __init__(
        self,
        content_store: ContentStore,
        registry: MetadataRegistry,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._content = content_store
        self._registry = registry
        self._skills = SkillService(content_store, registry, clock=clock)
        self._workflows = WorkflowService(content_store, registry, clock=clock)

    def optimize_skill(
        self,
        name: SkillName,
        optimizer: Optimizer,
        *,
        version: SemVer | None = None,
        target_model: ModelProfile | None = None,
        task_set: TaskSet | None = None,
        usage: SkillUsageStats | None = None,
        feedback: Mapping[str, Any] | None = None,
        metadata: Mapping[str, str] | None = None,
    ) -> SkillOptimizationOutcome:
        """Ask an optimizer for a skill proposal and commit it as pending."""
        record = self._registry.get_skill(name)
        if record is None:
            raise OptimizationError(f"skill {name!r} is not registered")
        current = record.release.current
        if current is None:
            raise OptimizationError(f"skill {name!r} has no released revision to optimize")
        request = self._request(
            AssetKind.SKILL,
            name,
            current.version,
            current.content_ref,
            target_model=target_model,
            task_set=task_set,
            usage=usage,
            feedback=feedback,
            metadata=metadata,
        )
        proposal = optimizer.propose(request)
        self._check_proposal(proposal, request, optimizer.optimizer_id)
        resolved = self._version(proposal, version)
        result = self._skills.import_skill(
            proposal.files,
            version=resolved,
            message=(
                f"optimize skill {name} {current.version} -> {resolved} "
                f"({proposal.optimizer_id})"
            ),
            proposed_by=proposal.optimizer_id,
            origin=RevisionOrigin.OPTIMIZER,
        )
        return SkillOptimizationOutcome(proposal=proposal, import_result=result)

    def optimize_workflow(
        self,
        name: SkillName,
        optimizer: Optimizer,
        *,
        version: SemVer | None = None,
        target_model: ModelProfile | None = None,
        task_set: TaskSet | None = None,
        feedback: Mapping[str, Any] | None = None,
        metadata: Mapping[str, str] | None = None,
    ) -> WorkflowOptimizationOutcome:
        """Ask an optimizer for a workflow proposal and commit it as pending."""
        record = self._registry.get_workflow(name)
        if record is None:
            raise OptimizationError(f"workflow {name!r} is not registered")
        current = record.release.current
        if current is None:
            raise OptimizationError(
                f"workflow {name!r} has no released revision to optimize"
            )
        request = self._request(
            AssetKind.WORKFLOW,
            name,
            current.version,
            current.content_ref,
            target_model=target_model,
            task_set=task_set,
            usage=None,
            feedback=feedback,
            metadata=metadata,
        )
        proposal = optimizer.propose(request)
        self._check_proposal(proposal, request, optimizer.optimizer_id)
        resolved = self._version(proposal, version)
        result = self._workflows.import_workflow(
            proposal.files,
            version=resolved,
            message=(
                f"optimize workflow {name} {current.version} -> {resolved} "
                f"({proposal.optimizer_id})"
            ),
            proposed_by=proposal.optimizer_id,
            origin=RevisionOrigin.OPTIMIZER,
        )
        return WorkflowOptimizationOutcome(proposal=proposal, import_result=result)

    def _request(
        self,
        kind: AssetKind,
        name: SkillName,
        base_version: SemVer,
        ref: ContentRef,
        *,
        target_model: ModelProfile | None,
        task_set: TaskSet | None,
        usage: SkillUsageStats | None,
        feedback: Mapping[str, Any] | None,
        metadata: Mapping[str, str] | None,
    ) -> OptimizerRequest:
        files = _text_files(self._content.read_revision(ref))
        return OptimizerRequest(
            asset_kind=kind,
            asset_name=name,
            base_version=base_version,
            base_files=files,
            target_model=target_model,
            task_set=task_set,
            usage=usage,
            feedback={} if feedback is None else feedback,
            metadata={} if metadata is None else metadata,
        )

    @staticmethod
    def _check_proposal(
        proposal: OptimizationProposal,
        request: OptimizerRequest,
        optimizer_id: str,
    ) -> None:
        if proposal.asset_kind is not request.asset_kind:
            raise OptimizationError(
                f"optimizer proposed {proposal.asset_kind.value}, expected "
                f"{request.asset_kind.value}"
            )
        if proposal.asset_name != request.asset_name:
            raise OptimizationError(
                f"optimizer proposed skill {proposal.asset_name!r}, expected "
                f"{request.asset_name!r}"
            )
        if proposal.base_version != request.base_version:
            raise OptimizationError(
                f"optimizer proposed from {proposal.base_version}, expected "
                f"{request.base_version}"
            )
        if proposal.optimizer_id != optimizer_id:
            raise OptimizationError(
                f"proposal optimizer_id {proposal.optimizer_id!r} does not match "
                f"adapter {optimizer_id!r}"
            )

    @staticmethod
    def _version(
        proposal: OptimizationProposal, requested: SemVer | None
    ) -> SemVer:
        resolved = requested if requested is not None else proposal.proposed_version
        if resolved is None:
            raise OptimizationError(
                "no candidate version was supplied and the proposal did not include "
                "proposed_version"
            )
        return resolved


def _text_files(files: Mapping[str, bytes]) -> dict[str, str]:
    decoded: dict[str, str] = {}
    for path, data in sorted(files.items()):
        try:
            decoded[path] = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise OptimizationError(
                f"file {path!r} is not UTF-8 text; optimizer adapters exchange text "
                "assets only"
            ) from exc
    return decoded
