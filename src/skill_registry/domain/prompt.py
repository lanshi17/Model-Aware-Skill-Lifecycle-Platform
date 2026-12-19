"""Prompt assets: an agent system prompt or reusable prompt template."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator

from skill_registry.domain.types import SkillName


class PromptDefinition(BaseModel):
    """A versioned prompt asset; its instructions are the model-facing text."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: SkillName
    instructions: str = Field(min_length=1)

    @field_validator("instructions")
    @classmethod
    def _instructions_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("prompt instructions must not be blank")
        return value
