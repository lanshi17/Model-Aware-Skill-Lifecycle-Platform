"""Model capability profiles consumed by the resolver."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from skill_lifecycle.domain.types import AdapterKey


class Capability(StrEnum):
    """Capabilities a model may expose to a resolved skill."""

    TOOL_USE = "tool-use"
    LONG_CONTEXT = "long-context"
    VISION = "vision"
    STRUCTURED_OUTPUT = "structured-output"
    REASONING = "reasoning"


class ModelProfile(BaseModel):
    """Registry record describing one model release."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    model_id: str = Field(min_length=1)
    provider: str = Field(min_length=1)
    display_name: str = Field(min_length=1)
    capabilities: frozenset[Capability] = Field(default_factory=frozenset)
    context_window: int = Field(gt=0)
    max_output_tokens: int = Field(gt=0)
    adapter_key: AdapterKey | None = None

    @field_validator("model_id")
    @classmethod
    def _no_whitespace(cls, value: str) -> str:
        if any(char.isspace() for char in value):
            raise ValueError("model id must not contain whitespace")
        return value

    @field_validator("max_output_tokens")
    @classmethod
    def _output_within_context(cls, value: int, info: ValidationInfo) -> int:
        context = info.data.get("context_window")
        if isinstance(context, int) and value > context:
            raise ValueError("max_output_tokens must not exceed context_window")
        return value
