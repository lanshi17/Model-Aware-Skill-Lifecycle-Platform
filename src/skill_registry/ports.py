"""Injectable interfaces for content storage and metadata persistence."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Protocol

from skill_registry.domain.model import ModelProfile
from skill_registry.domain.revision import AssetKind
from skill_registry.domain.types import ContentRef, SemVer, SkillName

if TYPE_CHECKING:
    from skill_registry.evolution.models import EvolutionExperiment
    from skill_registry.storage.records import PromptRecord, SkillRecord, WorkflowRecord


class ContentStore(Protocol):
    """Versioned storage for asset content; Git is the production backend."""

    def init(self) -> None:
        """Create the underlying store if it does not exist yet."""
        ...

    def commit_revision(
        self,
        *,
        asset_kind: AssetKind,
        asset_name: SkillName,
        version: SemVer,
        files: Mapping[str, str | bytes],
        message: str,
    ) -> ContentRef:
        """Persist one immutable revision and return its location."""
        ...

    def read_revision(self, ref: ContentRef) -> Mapping[str, bytes]:
        """Read every file stored under the revision's asset path."""
        ...

    def list_versions(
        self, asset_kind: AssetKind, asset_name: SkillName
    ) -> tuple[SemVer, ...]:
        """Return stored versions in ascending semantic order."""
        ...

    def resolve_version(
        self, asset_kind: AssetKind, asset_name: SkillName, version: SemVer
    ) -> ContentRef:
        """Return the location of an existing version."""
        ...


class TraceStore(Protocol):
    """Object-store seam for evaluation trace payloads keyed by trace_ref."""

    def save(self, trace_ref: str, payload: Mapping[str, Any]) -> None:
        """Persist one JSON payload; an existing ref may only be rewritten with
        identical content."""
        ...

    def load(self, trace_ref: str) -> Mapping[str, Any] | None:
        """Return the stored payload, or ``None`` when the trace is absent."""
        ...


class MetadataRegistry(Protocol):
    """Persistent metadata: model profiles and asset records.

    Saves are upserts keyed by model id or asset name. Content itself is not
    stored here; records point at content-store revisions.
    """

    def save_model_profile(self, profile: ModelProfile) -> None: ...

    def get_model_profile(self, model_id: str) -> ModelProfile | None: ...

    def list_model_profiles(self) -> tuple[ModelProfile, ...]: ...

    def delete_model_profile(self, model_id: str) -> bool: ...

    def save_skill(self, record: SkillRecord) -> None: ...

    def get_skill(self, name: SkillName) -> SkillRecord | None: ...

    def list_skills(self) -> tuple[SkillRecord, ...]: ...

    def delete_skill(self, name: SkillName) -> bool: ...

    def save_workflow(self, record: WorkflowRecord) -> None: ...

    def get_workflow(self, name: SkillName) -> WorkflowRecord | None: ...

    def list_workflows(self) -> tuple[WorkflowRecord, ...]: ...

    def delete_workflow(self, name: SkillName) -> bool: ...

    def save_prompt(self, record: PromptRecord) -> None: ...

    def get_prompt(self, name: SkillName) -> PromptRecord | None: ...

    def list_prompts(self) -> tuple[PromptRecord, ...]: ...

    def delete_prompt(self, name: SkillName) -> bool: ...


class ExperimentStore(Protocol):
    """Persistent record of Evolution Orchestrator experiments."""

    def save_experiment(self, experiment: EvolutionExperiment) -> None: ...

    def get_experiment(self, experiment_id: str) -> EvolutionExperiment | None: ...

    def list_experiments(self) -> tuple[EvolutionExperiment, ...]: ...
