"""Validation rules that preserve every issue for quarantine reporting."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, cast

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


def _require_fields(
    raw: dict[str, Any],
    fields: tuple[str, ...],
    issues: list[ValidationIssue],
) -> None:
    for field in fields:
        if field not in raw:
            issues.append(
                ValidationIssue("MISSING_FIELD", f"missing required field {field!r}")
            )


def _parse_config(
    raw: dict[str, Any], issues: list[ValidationIssue]
) -> str | None:
    if "config" not in raw:
        return None
    raw_config = raw.get("config")
    if not isinstance(raw_config, str):
        issues.append(ValidationIssue("INVALID_CONFIG", "config must be a string"))
        return None
    try:
        return RunConfig(raw_config).value
    except ValueError:
        issues.append(
            ValidationIssue("INVALID_CONFIG", f"unknown config {raw_config!r}")
        )
        return None


def _nonempty_text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value
    return None


def _case_string_missing(
    raw: dict[str, Any],
    field: str,
    value: Any,
) -> bool:
    optional_absent = value is None and field not in REQUIRED_CASE_FIELDS
    required_absent = field not in raw and field in REQUIRED_CASE_FIELDS
    return optional_absent or required_absent


def _case_string_value(
    raw: dict[str, Any],
    field: str,
    issues: list[ValidationIssue],
) -> str | None:
    value = raw.get(field)
    if _case_string_missing(raw, field, value):
        return None
    text = _nonempty_text(value)
    if text is not None:
        return text
    issues.append(
        ValidationIssue("INVALID_TYPE", f"{field} must be a non-empty string")
    )
    return None


def _parse_case_strings(
    raw: dict[str, Any], issues: list[ValidationIssue]
) -> dict[str, str]:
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
        value = _case_string_value(raw, field, issues)
        if value is not None:
            strings[field] = value
    return strings


def _summary_null_allowed(field: str, value: Any) -> bool:
    return value is None and field == "artifact_ref"


def _summary_string_issue_raw(raw: dict[str, Any], field: str) -> bool:
    return field in raw or field != "artifact_ref"


def _summary_string_value(
    raw: dict[str, Any],
    field: str,
    issues: list[ValidationIssue],
) -> str | None:
    value = raw.get(field)
    if _summary_null_allowed(field, value):
        return None
    text = _nonempty_text(value)
    if text is not None:
        return text
    if _summary_string_issue_raw(raw, field):
        issues.append(
            ValidationIssue("INVALID_TYPE", f"{field} must be a non-empty string")
        )
    return None


def _parse_summary_strings(
    raw: dict[str, Any], issues: list[ValidationIssue]
) -> dict[str, str]:
    strings: dict[str, str] = {}
    for field in ("task_set_id", "evaluator_id", "model_id", "artifact_ref"):
        value = _summary_string_value(raw, field, issues)
        if value is not None:
            strings[field] = value
    return strings


@dataclass(frozen=True)
class _CaseOutcome:
    success: bool | None
    quality: float | None
    cost: float | None
    latency: int | None
    tool_calls: int | None
    human: int | None
    regression: bool | None
    safety: bool | None
    trace_ref: Any


def _metrics_mapping(
    raw: dict[str, Any], issues: list[ValidationIssue]
) -> dict[str, Any]:
    metrics_raw = raw.get("metrics")
    if metrics_raw is None:
        return raw
    if isinstance(metrics_raw, dict):
        return cast("dict[str, Any]", metrics_raw)
    issues.append(ValidationIssue("INVALID_TYPE", "metrics must be an object"))
    return {}


def _require_summary_metrics(
    metrics: dict[str, Any], issues: list[ValidationIssue]
) -> None:
    for field in SUMMARY_METRIC_FIELDS:
        if field not in metrics:
            issues.append(
                ValidationIssue("MISSING_FIELD", f"missing summary metric {field!r}")
            )


def _unit_number(
    raw: dict[str, Any],
    field: str,
    issues: list[ValidationIssue],
    *,
    out_of_range_code: str,
    out_of_range_message: str,
) -> float | None:
    value = _number(raw, field, issues)
    if value is not None and not 0.0 <= value <= 1.0:
        issues.append(
            ValidationIssue(out_of_range_code, out_of_range_message)
        )
    return value


def _non_negative_cost(
    raw: dict[str, Any], issues: list[ValidationIssue]
) -> float | None:
    cost = _number(raw, "cost_usd", issues)
    if cost is not None and cost < 0:
        issues.append(ValidationIssue("NEGATIVE_COST", "cost_usd must not be negative"))
    return cost


def _check_latency_order(
    p50: int | None, p95: int | None, issues: list[ValidationIssue]
) -> None:
    if p50 is not None and p95 is not None and p50 > p95:
        issues.append(
            ValidationIssue(
                "LATENCY_ORDER",
                f"latency_p50_ms ({p50}) exceeds latency_p95_ms ({p95})",
            )
        )


def _parse_summary_metrics(
    raw: dict[str, Any], issues: list[ValidationIssue]
) -> dict[str, Any]:
    metrics = _metrics_mapping(raw, issues)
    _require_summary_metrics(metrics, issues)
    quality = _unit_number(
        metrics,
        "quality",
        issues,
        out_of_range_code="QUALITY_OUT_OF_RANGE",
        out_of_range_message="quality must be between 0 and 1",
    )
    success_rate = _unit_number(
        metrics,
        "success_rate",
        issues,
        out_of_range_code="SUCCESS_OUT_OF_RANGE",
        out_of_range_message="success_rate must be between 0 and 1",
    )
    cost = _non_negative_cost(metrics, issues)
    p50 = _integer(metrics, "latency_p50_ms", issues, negative_code="NEGATIVE_LATENCY")
    p95 = _integer(metrics, "latency_p95_ms", issues, negative_code="NEGATIVE_LATENCY")
    _check_latency_order(p50, p95, issues)
    return {
        "quality": quality,
        "success_rate": success_rate,
        "cost_usd": cost,
        "latency_p50_ms": p50,
        "latency_p95_ms": p95,
        "tool_calls": _integer(
            metrics, "tool_calls", issues, negative_code="NEGATIVE_VALUE"
        ),
        "human_interventions": _integer(
            metrics, "human_interventions", issues, negative_code="NEGATIVE_VALUE"
        ),
        "regressions": _integer(
            metrics, "regressions", issues, negative_code="NEGATIVE_VALUE"
        ),
        "safety_violations": _integer(
            metrics, "safety_violations", issues, negative_code="NEGATIVE_VALUE"
        ),
    }


def _parse_case_outcomes(
    raw: dict[str, Any], issues: list[ValidationIssue]
) -> _CaseOutcome:
    success = _boolean(raw, "success", issues, range_code="SUCCESS_OUT_OF_RANGE")
    quality = _unit_number(
        raw,
        "quality",
        issues,
        out_of_range_code="QUALITY_OUT_OF_RANGE",
        out_of_range_message="quality must be between 0 and 1",
    )
    cost = _non_negative_cost(raw, issues)
    latency = _integer(raw, "latency_ms", issues, negative_code="NEGATIVE_LATENCY")
    tool_calls = _integer(raw, "tool_calls", issues, negative_code="NEGATIVE_VALUE")
    human = _integer(
        raw, "human_interventions", issues, negative_code="NEGATIVE_VALUE"
    )
    regression = _boolean(raw, "regression", issues)
    safety = _boolean(raw, "safety_violation", issues)
    trace_ref = raw.get("trace_ref")
    if trace_ref is not None and not isinstance(trace_ref, str):
        issues.append(
            ValidationIssue("INVALID_TYPE", "trace_ref must be a string or null")
        )
    return _CaseOutcome(
        success=success,
        quality=quality,
        cost=cost,
        latency=latency,
        tool_calls=tool_calls,
        human=human,
        regression=regression,
        safety=safety,
        trace_ref=trace_ref,
    )


def _case_values(
    strings: dict[str, str],
    config_text: str | None,
    asset_version: str | None,
    workflow_version: str | None,
    outcome: _CaseOutcome,
) -> dict[str, Any]:
    return {
        "task_set_id": strings.get("task_set_id", ""),
        "evaluator_id": strings.get("evaluator_id", ""),
        "model_id": strings.get("model_id", ""),
        "config": config_text or "",
        "asset_version": asset_version or "",
        "workflow_version": workflow_version or "",
        "case_id": strings.get("case_id", ""),
        "success": outcome.success,
        "quality": outcome.quality,
        "cost_usd": outcome.cost,
        "latency_ms": outcome.latency,
        "tool_calls": outcome.tool_calls,
        "human_interventions": outcome.human,
        "regression": outcome.regression,
        "safety_violation": outcome.safety,
        "trace_ref": outcome.trace_ref,
        "artifact_ref": strings.get("artifact_ref", ""),
        "run_id": strings.get("run_id", ""),
        "comparison_id": strings.get("comparison_id", ""),
        "old_model_id": strings.get("old_model_id"),
        "new_model_id": strings.get("new_model_id"),
    }


def parse_case(raw: Any, *, line_number: int, raw_text: str) -> ParsedCase:
    record_hash = sha256_text(raw_text)
    if not isinstance(raw, dict):
        return ParsedCase(
            line_number=line_number,
            raw_text=raw_text,
            raw=None,
            values=None,
            issues=(
                ValidationIssue(
                    "RECORD_NOT_OBJECT",
                    "each JSONL line must be an object",
                ),
            ),
            record_hash=record_hash,
            payload_hash=record_hash,
        )

    issues: list[ValidationIssue] = []
    _require_fields(raw, REQUIRED_CASE_FIELDS, issues)
    strings = _parse_case_strings(raw, issues)
    config_text = _parse_config(raw, issues)
    asset_version = _optional_version(raw, "asset_version", issues)
    workflow_version = _optional_version(raw, "workflow_version", issues)
    if config_text is not None:
        issues.extend(config_issues(config_text, asset_version, workflow_version))
    outcome = _parse_case_outcomes(raw, issues)
    values = _case_values(
        strings,
        config_text,
        asset_version,
        workflow_version,
        outcome,
    )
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


def _not_object_summary(raw: Any) -> ParsedSummary:
    return ParsedSummary(
        raw={},
        values=None,
        issues=(
            ValidationIssue(
                "RECORD_NOT_OBJECT",
                "summary run must be an object",
            ),
        ),
        storable=False,
        valid=False,
        payload_hash=sha256_text(canonical_json(raw)),
    )


def _summary_values(
    strings: dict[str, str],
    config_text: str | None,
    asset_version: str | None,
    workflow_version: str | None,
    metric_values: dict[str, Any],
    *,
    old_model_id: str | None,
    new_model_id: str | None,
) -> dict[str, Any]:
    return {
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


def _summary_storable(
    strings: dict[str, str],
    config_text: str | None,
    metric_values: dict[str, Any],
) -> bool:
    identity_ok = all(
        strings.get(field)
        for field in ("task_set_id", "evaluator_id", "model_id")
    )
    metrics_ok = all(value is not None for value in metric_values.values())
    return bool(identity_ok and config_text is not None and metrics_ok)


def _parsed_summary(
    raw: dict[str, Any],
    issues: list[ValidationIssue],
    values: dict[str, Any],
    *,
    storable: bool,
) -> ParsedSummary:
    return ParsedSummary(
        raw=raw,
        values=values if storable else None,
        issues=tuple(issues),
        storable=storable,
        valid=not issues,
        payload_hash=sha256_text(canonical_json(raw)),
    )


def parse_summary_run(
    raw: Any,
    *,
    old_model_id: str | None,
    new_model_id: str | None,
) -> ParsedSummary:
    if not isinstance(raw, dict):
        return _not_object_summary(raw)
    issues: list[ValidationIssue] = []
    _require_fields(raw, ("task_set_id", "evaluator_id", "model_id", "config"), issues)
    strings = _parse_summary_strings(raw, issues)
    config_text = _parse_config(raw, issues)
    asset_version = _optional_version(raw, "asset_version", issues)
    workflow_version = _optional_version(raw, "workflow_version", issues)
    if config_text is not None:
        issues.extend(config_issues(config_text, asset_version, workflow_version))
    metric_values = _parse_summary_metrics(raw, issues)
    values = _summary_values(
        strings,
        config_text,
        asset_version,
        workflow_version,
        metric_values,
        old_model_id=old_model_id,
        new_model_id=new_model_id,
    )
    storable = _summary_storable(strings, config_text, metric_values)
    return _parsed_summary(raw, issues, values, storable=storable)


def _no_skill_version_issues(
    config: str,
    asset_version: str | None,
    workflow_version: str | None,
) -> list[ValidationIssue]:
    if config != RunConfig.NEW_NO_SKILL.value:
        return []
    if asset_version is None and workflow_version is None:
        return []
    return [
        ValidationIssue(
            "INVALID_CONFIG",
            "new-model+no-skill must not carry asset or workflow versions",
        )
    ]


def _optimized_workflow_issues(
    config: str,
    asset_version: str | None,
    workflow_version: str | None,
) -> list[ValidationIssue]:
    if config != RunConfig.NEW_OPTIMIZED_WORKFLOW.value:
        if workflow_version is None:
            return []
        return [
            ValidationIssue(
                "INVALID_CONFIG", f"{config} must not carry workflow_version"
            )
        ]
    issues: list[ValidationIssue] = []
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
    return issues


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
    issues.extend(
        _no_skill_version_issues(config, asset_version, workflow_version)
    )
    issues.extend(
        _optimized_workflow_issues(config, asset_version, workflow_version)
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


def _coerce_number(
    value: object,
    field: str,
    issues: list[ValidationIssue],
) -> float | None:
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


def _number(raw: dict[str, Any], field: str, issues: list[ValidationIssue]) -> float | None:
    if field not in raw:
        return None
    return _coerce_number(raw[field], field, issues)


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


def _parse_numeric_boolean(
    value: int | float,
    field: str,
    issues: list[ValidationIssue],
    *,
    range_code: str | None,
) -> bool | None:
    if range_code is not None and not 0.0 <= float(value) <= 1.0:
        issues.append(
            ValidationIssue(range_code, f"{field} must be between 0 and 1")
        )
        return None
    if value in (0, 1, 0.0, 1.0):
        return bool(value)
    issues.append(ValidationIssue("INVALID_TYPE", f"{field} must be a boolean"))
    return None


def _parse_boolean_value(
    value: object,
    field: str,
    issues: list[ValidationIssue],
    *,
    range_code: str | None,
) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return _parse_numeric_boolean(
            value,
            field,
            issues,
            range_code=range_code,
        )
    issues.append(ValidationIssue("INVALID_TYPE", f"{field} must be a boolean"))
    return None


def _boolean(
    raw: dict[str, Any],
    field: str,
    issues: list[ValidationIssue],
    *,
    range_code: str | None = None,
) -> bool | None:
    if field not in raw:
        return None
    return _parse_boolean_value(
        raw[field], field, issues, range_code=range_code
    )
