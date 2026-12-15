"""Validation rules that preserve every issue for quarantine reporting."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from skill_lifecycle.analytics.keys import canonical_json, sha256_text
from skill_lifecycle.domain.evaluation import RunConfig

REQUIRED_CASE_FIELDS = (
    "task_set_id",
    "evaluator_id",
    "model_id",
    "config",
    "asset_version",
    "workflow_version",
    "case_id",
    "success",
    "quality",
    "cost_usd",
    "latency_ms",
    "tool_calls",
    "human_interventions",
    "regression",
    "safety_violation",
    "trace_ref",
)

OUTCOME_HASH_FIELDS = (
    "success",
    "quality",
    "cost_usd",
    "latency_ms",
    "tool_calls",
    "human_interventions",
    "regression",
    "safety_violation",
    "trace_ref",
)

SUMMARY_METRIC_FIELDS = (
    "quality",
    "success_rate",
    "cost_usd",
    "latency_p50_ms",
    "latency_p95_ms",
    "tool_calls",
    "human_interventions",
    "regressions",
    "safety_violations",
)

_SKILL_BEARING = frozenset(
    {
        RunConfig.OLD_MODEL_OLD_SKILL.value,
        RunConfig.NEW_OLD_SKILL.value,
        RunConfig.NEW_CORE_ONLY.value,
        RunConfig.NEW_CORE_ADAPTER.value,
    }
)


@dataclass(frozen=True)
class ValidationIssue:
    reason_code: str
    detail: str


@dataclass(frozen=True)
class ParsedCase:
    line_number: int
    raw_text: str
    raw: dict[str, Any] | None
    values: dict[str, Any] | None
    issues: tuple[ValidationIssue, ...]
    record_hash: str
    payload_hash: str


@dataclass(frozen=True)
class ParsedSummary:
    raw: dict[str, Any]
    values: dict[str, Any] | None
    issues: tuple[ValidationIssue, ...]
    storable: bool
    valid: bool
    payload_hash: str


def parse_case(raw: Any, *, line_number: int, raw_text: str) -> ParsedCase:
    record_hash = sha256_text(raw_text)
    if not isinstance(raw, dict):
        return ParsedCase(
            line_number=line_number,
            raw_text=raw_text,
            raw=None,
            values=None,
            issues=(ValidationIssue("RECORD_NOT_OBJECT", "each JSONL line must be an object"),),
            record_hash=record_hash,
            payload_hash=record_hash,
        )

    issues: list[ValidationIssue] = []
    for field in REQUIRED_CASE_FIELDS:
        if field not in raw:
            issues.append(ValidationIssue("MISSING_FIELD", f"missing required field {field!r}"))

    strings: dict[str, str] = {}
    for field in (
        "task_set_id",
        "evaluator_id",
        "model_id",
        "case_id",
        "artifact_ref",
        "run_id",
        "comparison_id",
        "old_model_id",
        "new_model_id",
    ):
        value = raw.get(field)
        if value is None and field not in REQUIRED_CASE_FIELDS:
            continue
        if not isinstance(value, str) or not value.strip():
            if field in REQUIRED_CASE_FIELDS and field not in raw:
                continue
            issues.append(
                ValidationIssue("INVALID_TYPE", f"{field} must be a non-empty string")
            )
            continue
        strings[field] = value

    config_text: str | None = None
    raw_config = raw.get("config")
    if "config" in raw:
        if not isinstance(raw_config, str):
            issues.append(ValidationIssue("INVALID_CONFIG", "config must be a string"))
        else:
            try:
                config_text = RunConfig(raw_config).value
            except ValueError:
                issues.append(
                    ValidationIssue("INVALID_CONFIG", f"unknown config {raw_config!r}")
                )

    asset_version = _optional_version(raw, "asset_version", issues)
    workflow_version = _optional_version(raw, "workflow_version", issues)
    if config_text is not None:
        issues.extend(config_issues(config_text, asset_version, workflow_version))

    success = _boolean(raw, "success", issues, range_code="SUCCESS_OUT_OF_RANGE")
    quality = _number(raw, "quality", issues)
    if quality is not None and not 0.0 <= quality <= 1.0:
        issues.append(
            ValidationIssue("QUALITY_OUT_OF_RANGE", "quality must be between 0 and 1")
        )
    cost = _number(raw, "cost_usd", issues)
    if cost is not None and cost < 0:
        issues.append(ValidationIssue("NEGATIVE_COST", "cost_usd must not be negative"))
    latency = _integer(raw, "latency_ms", issues, negative_code="NEGATIVE_LATENCY")
    tool_calls = _integer(raw, "tool_calls", issues, negative_code="NEGATIVE_VALUE")
    human = _integer(
        raw, "human_interventions", issues, negative_code="NEGATIVE_VALUE"
    )
    regression = _boolean(raw, "regression", issues)
    safety = _boolean(raw, "safety_violation", issues)
    trace_ref = raw.get("trace_ref")
    if trace_ref is not None and not isinstance(trace_ref, str):
        issues.append(ValidationIssue("INVALID_TYPE", "trace_ref must be a string or null"))

    values: dict[str, Any] = {
        "task_set_id": strings.get("task_set_id", ""),
        "evaluator_id": strings.get("evaluator_id", ""),
        "model_id": strings.get("model_id", ""),
        "config": config_text or "",
        "asset_version": asset_version or "",
        "workflow_version": workflow_version or "",
        "case_id": strings.get("case_id", ""),
        "success": success,
        "quality": quality,
        "cost_usd": cost,
        "latency_ms": latency,
        "tool_calls": tool_calls,
        "human_interventions": human,
        "regression": regression,
        "safety_violation": safety,
        "trace_ref": trace_ref,
        "artifact_ref": strings.get("artifact_ref", ""),
        "run_id": strings.get("run_id", ""),
        "comparison_id": strings.get("comparison_id", ""),
        "old_model_id": strings.get("old_model_id"),
        "new_model_id": strings.get("new_model_id"),
    }
    payload_hash = sha256_text(
        canonical_json({field: values[field] for field in OUTCOME_HASH_FIELDS})
    )
    return ParsedCase(
        line_number=line_number,
        raw_text=raw_text,
        raw=raw,
        values=values,
        issues=tuple(issues),
        record_hash=record_hash,
        payload_hash=payload_hash,
    )


def parse_summary_run(
    raw: Any,
    *,
    old_model_id: str | None,
    new_model_id: str | None,
) -> ParsedSummary:
    if not isinstance(raw, dict):
        return ParsedSummary(
            raw={},
            values=None,
            issues=(ValidationIssue("RECORD_NOT_OBJECT", "summary run must be an object"),),
            storable=False,
            valid=False,
            payload_hash=sha256_text(canonical_json(raw)),
        )

    issues: list[ValidationIssue] = []
    for field in ("task_set_id", "evaluator_id", "model_id", "config"):
        if field not in raw:
            issues.append(ValidationIssue("MISSING_FIELD", f"missing required field {field!r}"))

    strings: dict[str, str] = {}
    for field in ("task_set_id", "evaluator_id", "model_id", "artifact_ref"):
        value = raw.get(field)
        if value is None and field == "artifact_ref":
            continue
        if not isinstance(value, str) or not value.strip():
            if field in raw or field != "artifact_ref":
                issues.append(
                    ValidationIssue("INVALID_TYPE", f"{field} must be a non-empty string")
                )
            continue
        strings[field] = value

    config_text: str | None = None
    raw_config = raw.get("config")
    if isinstance(raw_config, str):
        try:
            config_text = RunConfig(raw_config).value
        except ValueError:
            issues.append(ValidationIssue("INVALID_CONFIG", f"unknown config {raw_config!r}"))
    elif "config" in raw:
        issues.append(ValidationIssue("INVALID_CONFIG", "config must be a string"))

    asset_version = _optional_version(raw, "asset_version", issues)
    workflow_version = _optional_version(raw, "workflow_version", issues)
    if config_text is not None:
        issues.extend(config_issues(config_text, asset_version, workflow_version))

    metrics_raw = raw.get("metrics")
    if metrics_raw is None:
        metrics: dict[str, Any] = raw
    elif isinstance(metrics_raw, dict):
        metrics = metrics_raw
    else:
        issues.append(ValidationIssue("INVALID_TYPE", "metrics must be an object"))
        metrics = {}

    metric_values: dict[str, Any] = {}
    for field in SUMMARY_METRIC_FIELDS:
        if field not in metrics:
            issues.append(
                ValidationIssue("MISSING_FIELD", f"missing summary metric {field!r}")
            )

    quality = _number(metrics, "quality", issues)
    if quality is not None and not 0.0 <= quality <= 1.0:
        issues.append(
            ValidationIssue("QUALITY_OUT_OF_RANGE", "quality must be between 0 and 1")
        )
    success_rate = _number(metrics, "success_rate", issues)
    if success_rate is not None and not 0.0 <= success_rate <= 1.0:
        issues.append(
            ValidationIssue(
                "SUCCESS_OUT_OF_RANGE", "success_rate must be between 0 and 1"
            )
        )
    cost = _number(metrics, "cost_usd", issues)
    if cost is not None and cost < 0:
        issues.append(ValidationIssue("NEGATIVE_COST", "cost_usd must not be negative"))
    p50 = _integer(metrics, "latency_p50_ms", issues, negative_code="NEGATIVE_LATENCY")
    p95 = _integer(metrics, "latency_p95_ms", issues, negative_code="NEGATIVE_LATENCY")
    if p50 is not None and p95 is not None and p50 > p95:
        issues.append(
            ValidationIssue(
                "LATENCY_ORDER",
                f"latency_p50_ms ({p50}) exceeds latency_p95_ms ({p95})",
            )
        )
    tool_calls = _integer(metrics, "tool_calls", issues, negative_code="NEGATIVE_VALUE")
    human = _integer(
        metrics, "human_interventions", issues, negative_code="NEGATIVE_VALUE"
    )
    regressions = _integer(
        metrics, "regressions", issues, negative_code="NEGATIVE_VALUE"
    )
    safety = _integer(
        metrics, "safety_violations", issues, negative_code="NEGATIVE_VALUE"
    )
    metric_values = {
        "quality": quality,
        "success_rate": success_rate,
        "cost_usd": cost,
        "latency_p50_ms": p50,
        "latency_p95_ms": p95,
        "tool_calls": tool_calls,
        "human_interventions": human,
        "regressions": regressions,
        "safety_violations": safety,
    }

    values: dict[str, Any] = {
        "task_set_id": strings.get("task_set_id", ""),
        "evaluator_id": strings.get("evaluator_id", ""),
        "model_id": strings.get("model_id", ""),
        "config": config_text or "",
        "asset_version": asset_version or "",
        "workflow_version": workflow_version or "",
        "artifact_ref": strings.get("artifact_ref", ""),
        "old_model_id": old_model_id,
        "new_model_id": new_model_id,
        **metric_values,
    }
    identity_ok = all(strings.get(field) for field in ("task_set_id", "evaluator_id", "model_id"))
    metrics_ok = all(value is not None for value in metric_values.values())
    storable = bool(identity_ok and config_text is not None and metrics_ok)
    return ParsedSummary(
        raw=raw,
        values=values if storable else None,
        issues=tuple(issues),
        storable=storable,
        valid=not issues,
        payload_hash=sha256_text(canonical_json(raw)),
    )


def config_issues(
    config: str,
    asset_version: str | None,
    workflow_version: str | None,
) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    if config in _SKILL_BEARING and not asset_version:
        issues.append(
            ValidationIssue("INCOMPLETE_CONFIG", f"{config} requires asset_version")
        )
    if config == RunConfig.NEW_NO_SKILL.value and (
        asset_version is not None or workflow_version is not None
    ):
        issues.append(
            ValidationIssue(
                "INVALID_CONFIG",
                "new-model+no-skill must not carry asset or workflow versions",
            )
        )
    if config == RunConfig.NEW_OPTIMIZED_WORKFLOW.value:
        if not workflow_version:
            issues.append(
                ValidationIssue(
                    "INCOMPLETE_CONFIG",
                    "new-model+optimized-workflow requires workflow_version",
                )
            )
        if asset_version is not None:
            issues.append(
                ValidationIssue(
                    "INVALID_CONFIG",
                    "new-model+optimized-workflow must not carry asset_version",
                )
            )
    elif config != RunConfig.NEW_OPTIMIZED_WORKFLOW.value and workflow_version is not None:
        issues.append(
            ValidationIssue(
                "INVALID_CONFIG", f"{config} must not carry workflow_version"
            )
        )
    return issues


def _optional_version(
    raw: dict[str, Any], field: str, issues: list[ValidationIssue]
) -> str | None:
    if field not in raw or raw[field] is None:
        return None
    value = raw[field]
    if not isinstance(value, str) or not value.strip():
        issues.append(ValidationIssue("INVALID_TYPE", f"{field} must be a string or null"))
        return None
    return value


def _number(raw: dict[str, Any], field: str, issues: list[ValidationIssue]) -> float | None:
    if field not in raw:
        return None
    value = raw[field]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        issues.append(ValidationIssue("INVALID_TYPE", f"{field} must be numeric"))
        return None
    try:
        number = float(value)
    except OverflowError:
        issues.append(ValidationIssue("INVALID_VALUE", f"{field} is too large"))
        return None
    if not math.isfinite(number):
        issues.append(ValidationIssue("INVALID_VALUE", f"{field} must be finite"))
        return None
    return number


def _integer(
    raw: dict[str, Any],
    field: str,
    issues: list[ValidationIssue],
    *,
    negative_code: str,
) -> int | None:
    number = _number(raw, field, issues)
    if number is None:
        return None
    if not number.is_integer():
        issues.append(ValidationIssue("INVALID_TYPE", f"{field} must be an integer"))
        return None
    if number < 0:
        issues.append(ValidationIssue(negative_code, f"{field} must not be negative"))
        return int(number)
    return int(number)


def _boolean(
    raw: dict[str, Any],
    field: str,
    issues: list[ValidationIssue],
    *,
    range_code: str | None = None,
) -> bool | None:
    if field not in raw:
        return None
    value = raw[field]
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if range_code is not None and not 0.0 <= float(value) <= 1.0:
            issues.append(
                ValidationIssue(range_code, f"{field} must be between 0 and 1")
            )
            return None
        if value in (0, 1, 0.0, 1.0):
            return bool(value)
    issues.append(ValidationIssue("INVALID_TYPE", f"{field} must be a boolean"))
    return None
