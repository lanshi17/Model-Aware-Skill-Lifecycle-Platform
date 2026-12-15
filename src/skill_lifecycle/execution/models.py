"""Data contracts exchanged with external harnesses and evaluators."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class TaskCase(BaseModel):
    """One replayable input for a task set."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1)
    prompt: str = Field(min_length=1)
    metadata: Mapping[str, str] = Field(default_factory=dict)

    @field_validator("prompt")
    @classmethod
    def _prompt_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("prompt must not be blank")
        return value


class TaskSet(BaseModel):
    """Cases plus the evaluator that scores their outcomes."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task_set_id: str = Field(min_length=1)
    evaluator_id: str = Field(min_length=1)
    cases: tuple[TaskCase, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_case_ids(self) -> TaskSet:
        ids = [case.id for case in self.cases]
        if len(set(ids)) != len(ids):
            raise ValueError("task case ids must be unique")
        return self


class HarnessRequest(BaseModel):
    """One unit of work handed to an external agent harness."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task_set_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    prompt: str = Field(min_length=1)
    model_id: str = Field(min_length=1)
    instructions: str | None = None
    workdir: str | None = None
    metadata: Mapping[str, str] = Field(default_factory=dict)

    @field_validator("instructions")
    @classmethod
    def _instructions_not_blank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("instructions must be non-blank when provided")
        return value


class HarnessOutcome(BaseModel):
    """What a harness reports for one request; the evaluator supplies quality."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    success: bool
    quality: float = Field(ge=0, le=1)
    cost_usd: float = Field(ge=0)
    latency_ms: int = Field(ge=0)
    tool_calls: int = Field(ge=0)
    human_interventions: int = Field(ge=0)
    regression: bool = False
    safety_violation: bool = False
    trace_ref: str | None = None
    trace_payload: Mapping[str, Any] | None = None
    error: str | None = None

    @field_validator("trace_payload")
    @classmethod
    def _trace_payload_is_json(
        cls, value: Mapping[str, Any] | None
    ) -> Mapping[str, Any] | None:
        if value is None:
            return None
        try:
            json.dumps(value, sort_keys=True, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"trace_payload must be JSON-serializable: {exc}") from exc
        return value

    @model_validator(mode="after")
    def _trace_payload_needs_ref(self) -> HarnessOutcome:
        if self.trace_payload is not None and self.trace_ref is None:
            raise ValueError("trace_payload requires trace_ref")
        return self
