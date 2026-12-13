"""Skill definitions, model profiles, and adapter resolution."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from skill_lifecycle.domain.errors import AdapterNotAvailableError
from skill_lifecycle.domain.model import Capability, ModelProfile
from skill_lifecycle.domain.resolver import AdapterPolicy, resolve_skill
from skill_lifecycle.domain.skill import ModelAdapter, SkillCore, SkillDefinition


def _profile(adapter_key: str | None = None) -> ModelProfile:
    return ModelProfile(
        model_id="gpt-5.1",
        provider="openai",
        display_name="GPT-5.1",
        capabilities=frozenset({Capability.TOOL_USE}),
        context_window=200_000,
        max_output_tokens=8_192,
        adapter_key=adapter_key,
    )


def _skill() -> SkillDefinition:
    adapter = ModelAdapter(adapter_key="gpt-5", instructions="Prefer parallel tool calls.")
    return SkillDefinition(
        name="medical-literature",
        core=SkillCore(instructions="Shared evidence rules."),
        adapters={"gpt-5": adapter},
    )


def test_skill_rejects_mismatched_adapter_key() -> None:
    adapter = ModelAdapter(adapter_key="gpt-5", instructions="Prefer parallel tool calls.")
    with pytest.raises(ValidationError):
        SkillDefinition(
            name="medical-literature",
            core=SkillCore(instructions="Rules."),
            adapters={"claude": adapter},
        )


def test_skill_rejects_self_dependency() -> None:
    with pytest.raises(ValidationError):
        SkillDefinition(
            name="medical-literature",
            core=SkillCore(instructions="Rules."),
            dependencies=("medical-literature",),
        )


def test_profile_rejects_output_larger_than_context() -> None:
    with pytest.raises(ValidationError):
        ModelProfile(
            model_id="gpt-5.1",
            provider="openai",
            display_name="GPT-5.1",
            context_window=1_000,
            max_output_tokens=2_000,
        )


def test_profile_rejects_whitespace_in_model_id() -> None:
    with pytest.raises(ValidationError):
        ModelProfile(
            model_id="gpt 5.1",
            provider="openai",
            display_name="GPT-5.1",
            context_window=1_000,
            max_output_tokens=100,
        )


def test_resolve_applies_matching_adapter() -> None:
    resolved = resolve_skill(_skill(), _profile("gpt-5"))
    assert resolved.adapter_key == "gpt-5"
    assert resolved.degraded is False
    assert resolved.instructions == "Shared evidence rules.\n\nPrefer parallel tool calls."


def test_resolve_requires_adapter_when_policy_is_strict() -> None:
    with pytest.raises(AdapterNotAvailableError):
        resolve_skill(_skill(), _profile("claude"))


def test_resolve_can_fall_back_to_core() -> None:
    resolved = resolve_skill(
        _skill(), _profile("claude"), policy=AdapterPolicy.FALLBACK_TO_CORE
    )
    assert resolved.adapter_key is None
    assert resolved.degraded is True
    assert resolved.instructions == "Shared evidence rules."


def test_resolve_rejects_profile_without_adapter_key_when_skill_has_adapters() -> None:
    with pytest.raises(AdapterNotAvailableError):
        resolve_skill(_skill(), _profile())


def test_resolve_core_only_skill_is_not_degraded() -> None:
    skill = SkillDefinition(name="plain-skill", core=SkillCore(instructions="Only rules."))
    resolved = resolve_skill(skill, _profile())
    assert resolved.degraded is False
    assert resolved.adapter_key is None
