"""Combine a skill core with the adapter that matches a model profile."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from skill_lifecycle.domain.errors import AdapterNotAvailableError
from skill_lifecycle.domain.model import ModelProfile
from skill_lifecycle.domain.skill import Applicability, ModelAdapter, SkillDefinition
from skill_lifecycle.domain.types import AdapterKey, SkillName


class AdapterPolicy(StrEnum):
    """What to do when a profile has no matching adapter."""

    REQUIRE = "require"
    FALLBACK_TO_CORE = "fallback-to-core"


class ResolvedSkill(BaseModel):
    """Execution-ready instructions for one model profile."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: SkillName
    instructions: str = Field(min_length=1)
    adapter_key: AdapterKey | None = None
    degraded: bool = False
    references: tuple[str, ...] = ()
    scripts: tuple[str, ...] = ()
    applicability: Applicability


def _matching_adapter(
    definition: SkillDefinition,
    profile: ModelProfile,
) -> ModelAdapter | None:
    adapter_key = profile.adapter_key
    if adapter_key is None:
        return None
    return definition.adapters.get(adapter_key)


def _resolved_with_adapter(
    definition: SkillDefinition,
    adapter: ModelAdapter,
) -> ResolvedSkill:
    instructions = (
        f"{definition.core.instructions.rstrip()}\n\n{adapter.instructions.strip()}"
    )
    return ResolvedSkill(
        name=definition.name,
        instructions=instructions,
        adapter_key=adapter.adapter_key,
        degraded=False,
        references=definition.core.references,
        scripts=definition.core.scripts,
        applicability=definition.core.applicability,
    )


def _fallback_needed(
    definition: SkillDefinition,
    profile: ModelProfile,
) -> bool:
    return profile.adapter_key is not None or bool(definition.adapters)


def _resolve_fallback(
    definition: SkillDefinition,
    profile: ModelProfile,
    policy: AdapterPolicy,
) -> ResolvedSkill:
    fallback_needed = _fallback_needed(definition, profile)
    if fallback_needed and policy is AdapterPolicy.REQUIRE:
        raise AdapterNotAvailableError(definition.name, profile.adapter_key)
    return ResolvedSkill(
        name=definition.name,
        instructions=definition.core.instructions,
        adapter_key=None,
        degraded=fallback_needed,
        references=definition.core.references,
        scripts=definition.core.scripts,
        applicability=definition.core.applicability,
    )


def resolve_skill(
    definition: SkillDefinition,
    profile: ModelProfile,
    *,
    policy: AdapterPolicy = AdapterPolicy.REQUIRE,
) -> ResolvedSkill:
    """Return the core plus the profile's adapter, degrading only when allowed."""
    adapter = _matching_adapter(definition, profile)
    if adapter is not None:
        return _resolved_with_adapter(definition, adapter)
    return _resolve_fallback(definition, profile, policy)
