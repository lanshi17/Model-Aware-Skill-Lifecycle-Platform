"""Injectable interfaces for content storage and metadata persistence."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Protocol

from skill_lifecycle.domain.model import ModelProfile
from skill_lifecycle.domain.revision import AssetKind
from skill_lifecycle.domain.types import ContentRef, SemVer, SkillName

if TYPE_CHECKING:
    from skill_lifecycle.storage.records import SkillRecord, WorkflowRecord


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
