"""Stage validated optimizer proposals as pending asset candidates."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from skill_registry.domain.model import ModelProfile
from skill_registry.domain.revision import AssetKind, RevisionOrigin
from skill_registry.domain.types import ContentRef, SemVer, SkillName
from skill_registry.execution.models import TaskSet
from skill_registry.optimization.adapter import OptimizationError, Optimizer
from skill_registry.optimization.models import (
    OptimizationProposal,
    OptimizerRequest,
)
from skill_registry.ports import ContentStore, MetadataRegistry
from skill_registry.prompt_service import PromptImportResult, PromptService
from skill_registry.service import ImportResult, SkillService
from skill_registry.spec.bundle import parse_skill_bundle
from skill_registry.spec.prompt import parse_prompt_bundle
from skill_registry.spec.workflow import parse_workflow_bundle
from skill_registry.storage.records import PromptRecord, SkillRecord, WorkflowRecord
from skill_registry.usage import SkillUsageStats
from skill_registry.workflow_service import WorkflowImportResult, WorkflowService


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


@dataclass(frozen=True)
class PromptOptimizationOutcome:
    """A prompt proposal staged as a pending candidate."""

    proposal: OptimizationProposal
    import_result: PromptImportResult


OptimizationOutcome = (
    SkillOptimizationOutcome | WorkflowOptimizationOutcome | PromptOptimizationOutcome
)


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
        self._prompts = PromptService(content_store, registry, clock=clock)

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
        self._check_proposal_files(proposal)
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
        self._check_proposal_files(proposal)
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

    def optimize_prompt(
        self,
        name: SkillName,
        optimizer: Optimizer,
        *,
        version: SemVer | None = None,
        target_model: ModelProfile | None = None,
        task_set: TaskSet | None = None,
        feedback: Mapping[str, Any] | None = None,
        metadata: Mapping[str, str] | None = None,
    ) -> PromptOptimizationOutcome:
        """Ask an optimizer for a prompt proposal and commit it as pending."""
        record = self._registry.get_prompt(name)
        if record is None:
            raise OptimizationError(f"prompt {name!r} is not registered")
        current = record.release.current
        if current is None:
            raise OptimizationError(
                f"prompt {name!r} has no released revision to optimize"
            )
        request = self._request(
            AssetKind.PROMPT,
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
        self._check_proposal_files(proposal)
        resolved = self._version(proposal, version)
        result = self._prompts.import_prompt(
            proposal.files,
            version=resolved,
            message=(
                f"optimize prompt {name} {current.version} -> {resolved} "
                f"({proposal.optimizer_id})"
            ),
            proposed_by=proposal.optimizer_id,
            origin=RevisionOrigin.OPTIMIZER,
        )
        return PromptOptimizationOutcome(proposal=proposal, import_result=result)

    def stage_proposal(
        self,
        proposal: OptimizationProposal,
        *,
        version: SemVer | None = None,
    ) -> OptimizationOutcome:
        """Stage an externally produced proposal as a pending candidate."""
        kind = proposal.asset_kind
        name = proposal.asset_name
        record: SkillRecord | WorkflowRecord | PromptRecord | None
        if kind is AssetKind.SKILL:
            record = self._registry.get_skill(name)
            label = "skill"
        elif kind is AssetKind.WORKFLOW:
            record = self._registry.get_workflow(name)
            label = "workflow"
        else:
            record = self._registry.get_prompt(name)
            label = "prompt"
        if record is None:
            raise OptimizationError(f"{label} {name!r} is not registered")
        current = record.release.current
        if current is None:
            raise OptimizationError(
                f"{label} {name!r} has no released revision to optimize"
            )
        request = self._request(
            kind,
            name,
            current.version,
            current.content_ref,
            target_model=None,
            task_set=None,
            usage=None,
            feedback={},
            metadata=proposal.metadata,
        )
        self._check_proposal(proposal, request, proposal.optimizer_id)
        self._check_proposal_files(proposal)
        resolved = self._version(proposal, version)
        message = (
            f"stage proposal {label} {name} {current.version} -> {resolved} "
            f"({proposal.optimizer_id})"
        )
        if kind is AssetKind.SKILL:
            skill_result = self._skills.import_skill(
                proposal.files,
                version=resolved,
                message=message,
                proposed_by=proposal.optimizer_id,
                origin=RevisionOrigin.OPTIMIZER,
            )
            return SkillOptimizationOutcome(
                proposal=proposal, import_result=skill_result
            )
        if kind is AssetKind.WORKFLOW:
            workflow_result = self._workflows.import_workflow(
                proposal.files,
                version=resolved,
                message=message,
                proposed_by=proposal.optimizer_id,
                origin=RevisionOrigin.OPTIMIZER,
            )
            return WorkflowOptimizationOutcome(
                proposal=proposal, import_result=workflow_result
            )
        prompt_result = self._prompts.import_prompt(
            proposal.files,
            version=resolved,
            message=message,
            proposed_by=proposal.optimizer_id,
            origin=RevisionOrigin.OPTIMIZER,
        )
        return PromptOptimizationOutcome(proposal=proposal, import_result=prompt_result)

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
    def _check_proposal_files(proposal: OptimizationProposal) -> None:
        kind = proposal.asset_kind
        if kind is AssetKind.SKILL:
            bundle_name = parse_skill_bundle(proposal.files).require_skill().name
        elif kind is AssetKind.WORKFLOW:
            bundle_name = parse_workflow_bundle(proposal.files).name
        else:
            bundle_name = parse_prompt_bundle(proposal.files).name
        if bundle_name != proposal.asset_name:
            raise OptimizationError(
                f"proposal files describe {kind.value} {bundle_name!r}, "
                f"expected {proposal.asset_name!r}"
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
