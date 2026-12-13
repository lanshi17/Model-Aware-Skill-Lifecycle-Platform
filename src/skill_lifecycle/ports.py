"""Injectable interfaces for content storage and metadata persistence."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol

from skill_lifecycle.domain.revision import AssetKind
from skill_lifecycle.domain.types import ContentRef, SemVer, SkillName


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
