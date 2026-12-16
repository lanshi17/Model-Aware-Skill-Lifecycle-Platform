"""Application service tying AgentOpt upstreams to the management plane."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime

from skill_registry.agentopt.adapters import (
    EvaluatorOptimizer,
    SkillAnalyzer,
    SkillGenerator,
)
from skill_registry.agentopt.errors import AgentOptError
from skill_registry.agentopt.models import (
    EvaluatorOptimizationProposal,
    EvaluatorOptimizationRequest,
    SkillAnalysisReport,
    SkillAnalysisRequest,
    SkillGenerationProposal,
    SkillGenerationRequest,
)
from skill_registry.domain.model import ModelProfile
from skill_registry.domain.revision import ReleaseRevision, RevisionOrigin
from skill_registry.domain.types import SemVer, SkillName
from skill_registry.execution.models import TaskSet
from skill_registry.ports import ContentStore, MetadataRegistry
from skill_registry.service import ImportResult, SkillService
from skill_registry.storage.records import SkillRecord


@dataclass(frozen=True)
class SkillGenerationOutcome:
    """A Resource2Skill proposal staged as a pending candidate."""

    proposal: SkillGenerationProposal
    import_result: ImportResult


def _released_revision(
    record: SkillRecord, version: SemVer | None
) -> ReleaseRevision:
    if version is None:
        current = record.release.current
        if current is None:
            raise AgentOptError(
                f"skill {record.name!r} has no released revision"
            )
        return current
    for release in record.release.history:
        if release.version == version:
            return release
    raise AgentOptError(
        f"skill {record.name!r} has no released version {version!r}"
    )


def _text_files(files: Mapping[str, bytes]) -> dict[str, str]:
    decoded: dict[str, str] = {}
    for path, data in sorted(files.items()):
        try:
            decoded[path] = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise AgentOptError(
                f"file {path!r} is not UTF-8 text; AgentOpt adapters exchange "
                "text assets only"
            ) from exc
    return decoded


class AgentOptService:
    """Reads released assets and invokes external AgentOpt family adapters."""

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

    def analyze_skill(
        self,
        name: SkillName,
        analyzer: SkillAnalyzer,
        *,
        version: SemVer | None = None,
        task_set: TaskSet | None = None,
        metadata: Mapping[str, str] | None = None,
    ) -> SkillAnalysisReport:
        """Ask SkillLens to analyze one released skill revision."""
        record = self._skills.get_skill(name)
        release = _released_revision(record, version)
        files = _text_files(self._content.read_revision(release.content_ref))
        request = SkillAnalysisRequest(
            asset_name=record.name,
            base_version=release.version,
            files=files,
            task_set=task_set,
            metadata={} if metadata is None else metadata,
        )
        return analyzer.analyze(request)

    def generate_skill(
        self,
        name: SkillName,
        generator: SkillGenerator,
        *,
        resources: Mapping[str, str],
        version: SemVer | None = None,
        instructions: str | None = None,
        target_model: ModelProfile | None = None,
        metadata: Mapping[str, str] | None = None,
    ) -> SkillGenerationOutcome:
        """Ask Resource2Skill for a bundle and stage it as a pending candidate."""
        request = SkillGenerationRequest(
            skill_name=name,
            version=version,
            resources=resources,
            target_model=target_model,
            instructions=instructions,
            metadata={} if metadata is None else metadata,
        )
        proposal = generator.generate(request)
        if proposal.skill_name != name:
            raise AgentOptError(
                "Resource2Skill proposal skill_name does not match the request"
            )
        if (
            version is not None
            and proposal.version is not None
            and proposal.version != version
        ):
            raise AgentOptError(
                "Resource2Skill proposal version does not match the request"
            )
        resolved = version or proposal.version
        if resolved is None:
            raise AgentOptError(
                "no skill version was supplied and the proposal did not include one"
            )
        result = self._skills.import_skill(
            proposal.files,
            version=resolved,
            message=(
                f"generate skill {name} {resolved} "
                f"({proposal.generator_id})"
            ),
            proposed_by=proposal.generator_id,
            origin=RevisionOrigin.OPTIMIZER,
        )
        return SkillGenerationOutcome(proposal=proposal, import_result=result)

    def optimize_evaluator(
        self,
        optimizer: EvaluatorOptimizer,
        task_set: TaskSet,
        evaluator_spec: Mapping[str, object],
        *,
        feedback: Mapping[str, object] | None = None,
        metadata: Mapping[str, str] | None = None,
    ) -> EvaluatorOptimizationProposal:
        """Ask EvalOpt for a reusable evaluator specification."""
        request = EvaluatorOptimizationRequest(
            task_set=task_set,
            evaluator_spec=evaluator_spec,
            feedback={} if feedback is None else feedback,
            metadata={} if metadata is None else metadata,
        )
        return optimizer.optimize(request)
