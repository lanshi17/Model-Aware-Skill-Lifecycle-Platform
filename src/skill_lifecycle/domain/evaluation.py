"""Evaluation runs and model-upgrade comparisons."""

from __future__ import annotations

from enum import StrEnum
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from skill_lifecycle.domain.errors import ComparisonError
from skill_lifecycle.domain.types import SemVer


class RunConfig(StrEnum):
    """The six configurations compared when a model is upgraded."""

    OLD_MODEL_OLD_SKILL = "old-model+old-skill"
    NEW_NO_SKILL = "new-model+no-skill"
    NEW_OLD_SKILL = "new-model+old-skill"
    NEW_CORE_ONLY = "new-model+core-only"
    NEW_CORE_ADAPTER = "new-model+core-adapter"
    NEW_OPTIMIZED_WORKFLOW = "new-model+optimized-workflow"


NEW_MODEL_CONFIGS = frozenset(
    {
        RunConfig.NEW_NO_SKILL,
        RunConfig.NEW_OLD_SKILL,
        RunConfig.NEW_CORE_ONLY,
        RunConfig.NEW_CORE_ADAPTER,
        RunConfig.NEW_OPTIMIZED_WORKFLOW,
    }
)

_SKILL_BEARING = frozenset(
    {
        RunConfig.OLD_MODEL_OLD_SKILL,
        RunConfig.NEW_OLD_SKILL,
        RunConfig.NEW_CORE_ONLY,
        RunConfig.NEW_CORE_ADAPTER,
    }
)


class RunMetrics(BaseModel):
    """Observable outcomes recorded for one evaluation run."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    quality: float = Field(ge=0, le=1)
    success_rate: float = Field(ge=0, le=1)
    cost_usd: float = Field(ge=0)
    latency_p50_ms: int = Field(ge=0)
    latency_p95_ms: int = Field(ge=0)
    tool_calls: int = Field(ge=0)
    human_interventions: int = Field(ge=0)
    regressions: int = Field(ge=0)
    safety_violations: int = Field(ge=0)

    @model_validator(mode="after")
    def _latency_order(self) -> Self:
        if self.latency_p50_ms > self.latency_p95_ms:
            raise ValueError("latency_p50_ms must not exceed latency_p95_ms")
        return self


class EvaluationRun(BaseModel):
    """One configuration executed against one task set and evaluator."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    config: RunConfig
    model_id: str = Field(min_length=1)
    asset_version: SemVer | None = None
    workflow_version: SemVer | None = None
    task_set_id: str = Field(min_length=1)
    evaluator_id: str = Field(min_length=1)
    metrics: RunMetrics
    artifact_ref: str = Field(min_length=1)

    @model_validator(mode="after")
    def _config_assets(self) -> Self:
        _validate_skill_bearing_asset(self.config, self.asset_version)
        _validate_no_skill_versions(
            self.config, self.asset_version, self.workflow_version
        )
        _validate_workflow_version(self.config, self.workflow_version)
        return self


def _validate_skill_bearing_asset(
    config: RunConfig, asset_version: SemVer | None
) -> None:
    if config in _SKILL_BEARING and asset_version is None:
        raise ValueError(f"{config.value} requires asset_version")


def _validate_no_skill_versions(
    config: RunConfig,
    asset_version: SemVer | None,
    workflow_version: SemVer | None,
) -> None:
    if config is RunConfig.NEW_NO_SKILL and (
        asset_version is not None or workflow_version is not None
    ):
        raise ValueError("new-model+no-skill must not carry asset versions")


def _validate_workflow_version(
    config: RunConfig, workflow_version: SemVer | None
) -> None:
    if config is RunConfig.NEW_OPTIMIZED_WORKFLOW:
        if workflow_version is None:
            raise ValueError(
                "new-model+optimized-workflow requires workflow_version"
            )
        return
    if workflow_version is not None:
        raise ValueError(f"{config.value} must not carry workflow_version")


class MetricDelta(BaseModel):
    """One run's metrics minus the same model's no-skill baseline."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    quality: float
    success_rate: float
    cost_usd: float
    latency_p50_ms: int
    latency_p95_ms: int
    tool_calls: int
    human_interventions: int
    regressions: int
    safety_violations: int


def _validate_comparison_configs(runs: tuple[EvaluationRun, ...]) -> None:
    configs = [run.config for run in runs]
    if len(set(configs)) != len(configs):
        raise ValueError("each run config may appear at most once")
    missing = frozenset(RunConfig) - set(configs)
    if missing:
        raise ValueError(
            "comparison must include every run config, missing: "
            + ", ".join(sorted(config.value for config in missing))
        )


def _validate_comparison_scope(runs: tuple[EvaluationRun, ...]) -> None:
    if len({run.task_set_id for run in runs}) != 1:
        raise ValueError("all runs must use the same task set")
    if len({run.evaluator_id for run in runs}) != 1:
        raise ValueError("all runs must use the same evaluator")


def _validate_comparison_models(
    old_model_id: str,
    new_model_id: str,
    runs: tuple[EvaluationRun, ...],
) -> None:
    for run in runs:
        expected = (
            old_model_id
            if run.config is RunConfig.OLD_MODEL_OLD_SKILL
            else new_model_id
        )
        if run.model_id != expected:
            raise ValueError(
                f"{run.config.value} must run on {expected!r}, got {run.model_id!r}"
            )


class UpgradeComparison(BaseModel):
    """The documented six-configuration comparison for one model upgrade."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    old_model_id: str = Field(min_length=1)
    new_model_id: str = Field(min_length=1)
    runs: tuple[EvaluationRun, ...] = Field(min_length=2)

    @model_validator(mode="after")
    def _comparable(self) -> Self:
        _validate_comparison_configs(self.runs)
        _validate_comparison_scope(self.runs)
        _validate_comparison_models(self.old_model_id, self.new_model_id, self.runs)
        return self

    def run_for(self, config: RunConfig) -> EvaluationRun:
        for run in self.runs:
            if run.config is config:
                return run
        raise ComparisonError(f"comparison has no {config.value} run")

    @property
    def baseline(self) -> EvaluationRun:
        return self.run_for(RunConfig.NEW_NO_SKILL)

    def skill_lift(self, config: RunConfig) -> float:
        """Quality gain over the same model's no-skill baseline."""
        if config is RunConfig.NEW_NO_SKILL or config is RunConfig.OLD_MODEL_OLD_SKILL:
            raise ComparisonError(f"skill lift is undefined for {config.value}")
        return self.run_for(config).metrics.quality - self.baseline.metrics.quality

    def delta(self, config: RunConfig) -> MetricDelta:
        """Per-metric difference from the no-skill baseline."""
        run = self.run_for(config)
        baseline = self.baseline.metrics
        metrics = run.metrics
        return MetricDelta(
            quality=metrics.quality - baseline.quality,
            success_rate=metrics.success_rate - baseline.success_rate,
            cost_usd=metrics.cost_usd - baseline.cost_usd,
            latency_p50_ms=metrics.latency_p50_ms - baseline.latency_p50_ms,
            latency_p95_ms=metrics.latency_p95_ms - baseline.latency_p95_ms,
            tool_calls=metrics.tool_calls - baseline.tool_calls,
            human_interventions=metrics.human_interventions
            - baseline.human_interventions,
            regressions=metrics.regressions - baseline.regressions,
            safety_violations=metrics.safety_violations - baseline.safety_violations,
        )
