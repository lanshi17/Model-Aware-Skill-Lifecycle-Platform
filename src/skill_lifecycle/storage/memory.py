"""In-memory metadata registry for tests and single-process use."""

from __future__ import annotations

from skill_lifecycle.domain.model import ModelProfile
from skill_lifecycle.domain.types import SkillName
from skill_lifecycle.ports import MetadataRegistry
from skill_lifecycle.storage.records import SkillRecord, WorkflowRecord


class InMemoryMetadataRegistry(MetadataRegistry):
    """Upsert-only registry backed by dicts; data is lost on process exit."""

    def __init__(self) -> None:
        self._profiles: dict[str, ModelProfile] = {}
        self._skills: dict[str, SkillRecord] = {}
        self._workflows: dict[str, WorkflowRecord] = {}

    def save_model_profile(self, profile: ModelProfile) -> None:
        self._profiles[profile.model_id] = profile

    def get_model_profile(self, model_id: str) -> ModelProfile | None:
        return self._profiles.get(model_id)

    def list_model_profiles(self) -> tuple[ModelProfile, ...]:
        return tuple(self._profiles[key] for key in sorted(self._profiles))

    def delete_model_profile(self, model_id: str) -> bool:
        return self._profiles.pop(model_id, None) is not None

    def save_skill(self, record: SkillRecord) -> None:
        self._skills[record.name] = record

    def get_skill(self, name: SkillName) -> SkillRecord | None:
        return self._skills.get(name)

    def list_skills(self) -> tuple[SkillRecord, ...]:
        return tuple(self._skills[key] for key in sorted(self._skills))

    def delete_skill(self, name: SkillName) -> bool:
        return self._skills.pop(name, None) is not None

    def save_workflow(self, record: WorkflowRecord) -> None:
        self._workflows[record.name] = record

    def get_workflow(self, name: SkillName) -> WorkflowRecord | None:
        return self._workflows.get(name)

    def list_workflows(self) -> tuple[WorkflowRecord, ...]:
        return tuple(self._workflows[key] for key in sorted(self._workflows))

    def delete_workflow(self, name: SkillName) -> bool:
        return self._workflows.pop(name, None) is not None
