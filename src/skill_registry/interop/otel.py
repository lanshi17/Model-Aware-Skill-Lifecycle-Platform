"""Export lifecycle events and evaluation records as OTLP/JSON.

This maps the ledger and ``evaluate --records-dir`` outputs onto the
OpenTelemetry GenAI semantic conventions (Development, pinned to the 1.46.0
line). The ledger remains the source of truth; export is a post-processing
step and never writes back into the ledger or registry.
"""

from __future__ import annotations

import hashlib
import json
import sys
import urllib.error
import urllib.request
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
)

from skill_registry import __version__
from skill_registry.domain.errors import LifecycleError
from skill_registry.events import (
    EventKind,
    EventLedger,
    LifecycleEvent,
    default_skills_root,
    resolve_event_log,
)
from skill_registry.execution.records import (
    EVALUATION_META_FILENAME,
    EvaluationCaseRecord,
    validate_run_id,
)
from skill_registry.storage.traces import DirectoryTraceStore, TraceStoreError

GENAI_SEMCONV_VERSION = "1.46.0"
SUPPORTED_SEMCONV_VERSIONS = (GENAI_SEMCONV_VERSION,)
SCOPE_NAME = "skill_registry.interop.otel"

_SPAN_KIND_INTERNAL = 1
_SPAN_KIND_CLIENT = 3
_STATUS_CODE_OK = 1


class OtelExportError(LifecycleError):
    """An OTLP export input or output could not be processed."""


class OtelExportRequest(BaseModel):
    """Inputs for one OTLP/JSON export run."""

    model_config = ConfigDict(extra="forbid")

    source: Literal["events", "evaluation", "metrics"]
    event_log: Path | None = None
    skills_root: Path | None = None
    records_dir: Path | None = None
    run_id: str | None = None
    trace_dir: Path | None = None
    since: datetime | None = None
    include_payload: bool = False
    skill_name: str | None = Field(default=None, min_length=1)
    harness_id: str | None = Field(default=None, min_length=1)
    semconv_version: str = GENAI_SEMCONV_VERSION
    output: Path | None = None
    otlp_endpoint: str | None = None

    @field_validator("semconv_version")
    @classmethod
    def _supported_semconv_version(cls, value: str) -> str:
        if value not in SUPPORTED_SEMCONV_VERSIONS:
            raise ValueError(
                "unsupported GenAI semconv version "
                f"{value!r}; supported: {', '.join(SUPPORTED_SEMCONV_VERSIONS)}"
            )
        return value


class OtelExportResult(BaseModel):
    """Counts produced by one export run."""

    model_config = ConfigDict(extra="forbid")

    source: str
    batches: int
    spans: int
    events: int = 0
    records: int = 0
    metric_points: int = 0
    posted: int = 0
    output: str | None = None


def _attr_value(value: Any) -> dict[str, Any] | None:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, str):
        return {"stringValue": value}
    return None


def _attributes(values: Mapping[str, Any]) -> list[dict[str, Any]]:
    attributes: list[dict[str, Any]] = []
    for key in sorted(values):
        value = _attr_value(values[key])
        if value is not None:
            attributes.append({"key": key, "value": value})
    return attributes


def _stable_id(prefix: str, key: str, length: int) -> str:
    return hashlib.sha256(f"{prefix}:{key}".encode()).hexdigest()[:length]


def _event_key(event: LifecycleEvent) -> str:
    return "|".join(
        (
            event.device,
            event.event.value,
            event.skill or "",
            event.ts.isoformat(),
            json.dumps(
                dict(event.data),
                sort_keys=True,
                default=str,
                ensure_ascii=False,
            ),
        )
    )


def _event_nanos(event: LifecycleEvent) -> str:
    return str(int(event.ts.timestamp() * 1_000_000_000))


def _span(
    *,
    trace_id: str,
    span_id: str,
    parent_span_id: str | None,
    name: str,
    kind: int,
    start_ns: str,
    end_ns: str,
    attributes: Mapping[str, Any],
) -> dict[str, Any]:
    span: dict[str, Any] = {
        "traceId": trace_id,
        "spanId": span_id,
        "name": name,
        "kind": kind,
        "startTimeUnixNano": start_ns,
        "endTimeUnixNano": end_ns,
        "attributes": _attributes(attributes),
        "status": {"code": _STATUS_CODE_OK},
    }
    if parent_span_id is not None:
        span["parentSpanId"] = parent_span_id
    return span


def _resource_attributes(semconv_version: str) -> dict[str, Any]:
    return {
        "service.name": "skill-registry",
        "skill_registry.semconv_version": semconv_version,
    }


def _batch(
    spans: Sequence[Mapping[str, Any]],
    semconv_version: str = GENAI_SEMCONV_VERSION,
) -> dict[str, Any]:
    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": _attributes(
                        _resource_attributes(semconv_version)
                    )
                },
                "scopeSpans": [
                    {
                        "scope": {
                            "name": SCOPE_NAME,
                            "version": __version__,
                        },
                        "spans": list(spans),
                    }
                ],
            }
        ]
    }


def _search_hits(event: LifecycleEvent) -> list[Mapping[str, Any]]:
    raw = event.data.get("hits")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def _search_top_hit(hits: Sequence[Mapping[str, Any]]) -> str:
    def rank_key(item: Mapping[str, Any]) -> int:
        rank = item.get("rank")
        if isinstance(rank, int) and not isinstance(rank, bool):
            return rank
        return 10**9

    ranked = sorted(hits, key=rank_key)
    for item in ranked:
        name = item.get("name")
        if isinstance(name, str):
            return name
    return ""


def _search_attributes(
    event: LifecycleEvent,
    *,
    include_payload: bool,
) -> dict[str, Any]:
    query = event.detail
    hits = _search_hits(event)
    raw_weight = event.data.get("usage_weight", 0.0)
    weight = (
        float(raw_weight)
        if isinstance(raw_weight, (int, float))
        and not isinstance(raw_weight, bool)
        else 0.0
    )
    attributes: dict[str, Any] = {
        "skill_registry.query.length": len(query),
        "skill_registry.query.sha256": hashlib.sha256(
            query.encode("utf-8")
        ).hexdigest(),
        "skill_registry.search.hits": len(hits),
        "skill_registry.search.top_hit": _search_top_hit(hits),
        "skill_registry.usage_weight": weight,
    }
    if include_payload:
        attributes["skill_registry.detail"] = event.detail
    return attributes


def _read_attributes(
    event: LifecycleEvent,
    *,
    include_payload: bool,
) -> dict[str, Any]:
    attributes: dict[str, Any] = {
        "skill_registry.event": EventKind.SKILL_READ.value,
        "skill_registry.device": event.device,
        "skill_registry.source": event.source,
    }
    if event.skill is not None:
        attributes["skill_registry.skill.name"] = event.skill
    if include_payload:
        attributes["skill_registry.detail"] = event.detail
    return attributes


def _lifecycle_attributes(
    event: LifecycleEvent,
    *,
    include_payload: bool,
) -> dict[str, Any]:
    attributes: dict[str, Any] = {
        "skill_registry.event": event.event.value,
    }
    if event.skill is not None:
        attributes["skill_registry.skill.name"] = event.skill
    version = event.data.get("version")
    if isinstance(version, str) and version:
        attributes["skill_registry.version"] = version
    reviewer = event.data.get("reviewer")
    if isinstance(reviewer, str) and reviewer:
        attributes["skill_registry.reviewer"] = reviewer
    if include_payload:
        attributes["skill_registry.detail"] = event.detail
    return attributes


def event_span(
    event: LifecycleEvent, *, include_payload: bool = False
) -> dict[str, Any]:
    """Build one OTLP span object from one lifecycle event."""
    key = _event_key(event)
    trace_id = _stable_id("trace", key, 32)
    span_id = _stable_id("span", key, 16)
    start = _event_nanos(event)
    if event.event is EventKind.SKILL_READ:
        return _span(
            trace_id=trace_id,
            span_id=span_id,
            parent_span_id=None,
            name="skill.read",
            kind=_SPAN_KIND_INTERNAL,
            start_ns=start,
            end_ns=start,
            attributes=_read_attributes(
                event, include_payload=include_payload
            ),
        )
    if event.event is EventKind.SKILL_SEARCH:
        return _span(
            trace_id=trace_id,
            span_id=span_id,
            parent_span_id=None,
            name="skill.search",
            kind=_SPAN_KIND_INTERNAL,
            start_ns=start,
            end_ns=start,
            attributes=_search_attributes(
                event, include_payload=include_payload
            ),
        )
    return _span(
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=None,
        name="skill-registry.lifecycle",
        kind=_SPAN_KIND_INTERNAL,
        start_ns=start,
        end_ns=start,
        attributes=_lifecycle_attributes(
            event, include_payload=include_payload
        ),
    )


def _record_key(record: EvaluationCaseRecord) -> str:
    return "|".join(
        (
            record.run_id,
            record.config.value,
            record.model_id,
            record.task_set_id,
            record.evaluator_id,
            record.case_id,
            record.comparison_id or "",
            record.artifact_ref,
        )
    )


def _usage_attributes(usage: Mapping[str, Any]) -> dict[str, Any]:
    attributes: dict[str, Any] = {}
    pairs = (
        ("gen_ai.usage.input_tokens", ("input_tokens", "inputTokens")),
        ("gen_ai.usage.output_tokens", ("output_tokens", "outputTokens")),
    )
    for attr_name, keys in pairs:
        for key in keys:
            value = usage.get(key)
            if (
                isinstance(value, int)
                and not isinstance(value, bool)
                and value >= 0
            ):
                attributes[attr_name] = value
                break
    return attributes


def _evaluation_attributes(
    record: EvaluationCaseRecord,
    payload: Mapping[str, Any] | None,
    *,
    include_payload: bool,
    skill_name: str | None = None,
    harness_id: str | None = None,
) -> dict[str, Any]:
    agent_name = _agent_name(record, harness_id)
    attributes: dict[str, Any] = {
        "gen_ai.operation.name": "invoke_agent",
        "gen_ai.agent.name": agent_name,
        "gen_ai.request.model": record.model_id,
        "skill_registry.task_set.id": record.task_set_id,
        "skill_registry.evaluator.id": record.evaluator_id,
        "skill_registry.eval.config": record.config.value,
        "skill_registry.eval.case.id": record.case_id,
        "skill_registry.eval.run.id": record.run_id,
        "skill_registry.eval.success": record.success,
        "skill_registry.eval.quality": float(record.quality),
        "skill_registry.eval.cost_usd": float(record.cost_usd),
        "skill_registry.eval.latency_ms": record.latency_ms,
        "skill_registry.eval.tool_calls": record.tool_calls,
        "skill_registry.eval.human_interventions": (
            record.human_interventions
        ),
        "skill_registry.eval.regression": record.regression,
        "skill_registry.eval.safety_violation": (
            record.safety_violation
        ),
    }
    if skill_name is not None:
        attributes["skill_registry.skill.name"] = skill_name
    if record.asset_version is not None:
        attributes["skill_registry.skill.version"] = record.asset_version
    if record.workflow_version is not None:
        attributes["skill_registry.workflow.version"] = (
            record.workflow_version
        )
    if payload is not None:
        usage = payload.get("usage")
        if isinstance(usage, dict):
            attributes.update(_usage_attributes(usage))
        if include_payload:
            final_text = payload.get("final_text")
            if isinstance(final_text, str):
                attributes["skill_registry.final_text"] = final_text
    return attributes


def _agent_name(
    record: EvaluationCaseRecord, harness_id: str | None
) -> str:
    if harness_id is not None:
        return harness_id
    trace_ref = record.trace_ref
    if trace_ref is not None and trace_ref.startswith("acp/"):
        parts = trace_ref.split("/")
        if len(parts) >= 3 and parts[1]:
            return parts[1]
    return record.model_id


def _tool_spans(
    record: EvaluationCaseRecord,
    parent: Mapping[str, Any],
    payload: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    if payload is None:
        return []
    raw_calls = payload.get("tool_calls")
    if not isinstance(raw_calls, list):
        return []
    spans: list[dict[str, Any]] = []
    base = _record_key(record)
    for index, raw in enumerate(raw_calls):
        if isinstance(raw, dict):
            name_value = raw.get("name", raw.get("tool_name", "tool"))
        else:
            name_value = str(raw)
        name = str(name_value)
        span_id = _stable_id(
            "tool-span", f"{base}|{index}|{name}", 16
        )
        spans.append(
            _span(
                trace_id=str(parent["traceId"]),
                span_id=span_id,
                parent_span_id=str(parent["spanId"]),
                name=f"execute_tool {name}",
                kind=_SPAN_KIND_INTERNAL,
                start_ns=str(parent["startTimeUnixNano"]),
                end_ns=str(parent["endTimeUnixNano"]),
                attributes={
                    "gen_ai.operation.name": "execute_tool",
                    "gen_ai.tool.name": name,
                },
            )
        )
    return spans


def evaluation_record_spans(
    record: EvaluationCaseRecord,
    payload: Mapping[str, Any] | None = None,
    *,
    include_payload: bool = False,
    skill_name: str | None = None,
    harness_id: str | None = None,
) -> tuple[dict[str, Any], ...]:
    """Build the invoke_agent span and execute_tool child spans."""
    key = _record_key(record)
    trace_id = _stable_id("trace", key, 32)
    span_id = _stable_id("span", key, 16)
    start_ns = "0"
    end_ns = str(max(0, record.latency_ms) * 1_000_000)
    parent = _span(
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=None,
        name=f"invoke_agent {_agent_name(record, harness_id)}",
        kind=_SPAN_KIND_CLIENT,
        start_ns=start_ns,
        end_ns=end_ns,
        attributes=_evaluation_attributes(
            record,
            payload,
            include_payload=include_payload,
            skill_name=skill_name,
            harness_id=harness_id,
        ),
    )
    return (parent, *_tool_spans(record, parent, payload))


def _resolve_event_log(request: OtelExportRequest) -> Path:
    explicit = (
        None if request.event_log is None else request.event_log.expanduser()
    )
    skills_root = (
        default_skills_root()
        if request.skills_root is None
        else request.skills_root.expanduser()
    )
    path = resolve_event_log(explicit, skills_root=skills_root)
    if path is None:
        raise OtelExportError(
            "event ledger is disabled by SKILL_REGISTRY_EVENTS"
        )
    return path


def _read_events(request: OtelExportRequest) -> tuple[LifecycleEvent, ...]:
    path = _resolve_event_log(request)
    events = EventLedger(path).read()
    if request.since is None:
        return events
    return tuple(
        event
        for event in events
        if event.ts >= request.since
    )


def _record_files(request: OtelExportRequest) -> tuple[Path, ...]:
    if request.records_dir is None:
        raise OtelExportError(
            "--records-dir is required for --source evaluation"
        )
    root = request.records_dir.expanduser()
    if not root.is_dir():
        raise OtelExportError(f"records directory {root} does not exist")
    if request.run_id is not None:
        try:
            validate_run_id(request.run_id)
        except ValueError as exc:
            raise OtelExportError(str(exc)) from exc
        run_dir = root / request.run_id
        if not run_dir.is_dir():
            raise OtelExportError(f"run directory {run_dir} does not exist")
        return tuple(sorted(run_dir.glob("*.jsonl")))
    direct = tuple(sorted(root.glob("*.jsonl")))
    if direct:
        return direct
    return tuple(sorted(root.glob("*/*.jsonl")))


def _run_metadata(directory: Path) -> Mapping[str, str]:
    path = directory / EVALUATION_META_FILENAME
    if not path.is_file():
        return {}
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise OtelExportError(
            f"could not read evaluation metadata {path}: {exc}"
        ) from exc
    try:
        payload: Any = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise OtelExportError(
            f"evaluation metadata {path} is not valid JSON: {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise OtelExportError(
            f"evaluation metadata {path} must contain a JSON object"
        )
    result: dict[str, str] = {}
    for key, value in payload.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise OtelExportError(
                f"evaluation metadata {path} must contain string values"
            )
        result[key] = value
    return result


def _read_records(
    request: OtelExportRequest,
) -> tuple[tuple[EvaluationCaseRecord, Mapping[str, str]], ...]:
    records: list[tuple[EvaluationCaseRecord, Mapping[str, str]]] = []
    for path in _record_files(request):
        metadata = _run_metadata(path.parent)
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise OtelExportError(
                f"could not read records file {path}: {exc}"
            ) from exc
        for number, line in enumerate(lines, start=1):
            if not line.strip():
                continue
            try:
                payload: Any = json.loads(line)
                records.append(
                    (EvaluationCaseRecord.model_validate(payload), metadata)
                )
            except (json.JSONDecodeError, ValidationError) as exc:
                raise OtelExportError(
                    f"{path}:{number} is not a valid evaluation record: {exc}"
                ) from exc
    return tuple(records)


def _trace_payload_for(
    record: EvaluationCaseRecord,
    store: DirectoryTraceStore | None,
) -> Mapping[str, Any] | None:
    if store is None or record.trace_ref is None:
        return None
    try:
        return store.load(record.trace_ref)
    except TraceStoreError as exc:
        raise OtelExportError(str(exc)) from exc


def _data_point(
    attributes: Mapping[str, Any],
    value: int | float,
    *,
    start_ns: str,
    time_ns: str,
) -> dict[str, Any]:
    point: dict[str, Any] = {
        "attributes": _attributes(attributes),
        "startTimeUnixNano": start_ns,
        "timeUnixNano": time_ns,
    }
    if isinstance(value, int) and not isinstance(value, bool):
        point["asInt"] = str(value)
    else:
        point["asDouble"] = float(value)
    return point


def _sum_metric(
    name: str,
    description: str,
    unit: str,
    points: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "unit": unit,
        "sum": {
            "aggregationTemporality": 2,
            "isMonotonic": True,
            "dataPoints": list(points),
        },
    }


def _gauge_metric(
    name: str,
    description: str,
    unit: str,
    points: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "unit": unit,
        "gauge": {"dataPoints": list(points)},
    }


def _metrics_batch(
    metrics: Sequence[Mapping[str, Any]],
    semconv_version: str,
) -> dict[str, Any]:
    return {
        "resourceMetrics": [
            {
                "resource": {
                    "attributes": _attributes(
                        _resource_attributes(semconv_version)
                    )
                },
                "scopeMetrics": [
                    {
                        "scope": {
                            "name": SCOPE_NAME,
                            "version": __version__,
                        },
                        "metrics": list(metrics),
                    }
                ],
            }
        ]
    }


def _time_bounds(events: Sequence[LifecycleEvent]) -> tuple[str, str]:
    nanos = [_event_nanos(event) for event in events]
    numeric = [int(value) for value in nanos]
    return str(min(numeric)), str(max(numeric))


def _event_metrics(
    events: Sequence[LifecycleEvent],
) -> list[dict[str, Any]]:
    reads: dict[tuple[str, str], list[LifecycleEvent]] = {}
    searches: dict[str, list[LifecycleEvent]] = {}
    lifecycle: dict[tuple[str, str], list[LifecycleEvent]] = {}
    for event in events:
        if event.event is EventKind.SKILL_READ:
            reads.setdefault(
                (event.skill or "", event.source), []
            ).append(event)
        elif event.event is EventKind.SKILL_SEARCH:
            searches.setdefault(event.source, []).append(event)
        else:
            lifecycle.setdefault(
                (event.event.value, event.source), []
            ).append(event)
    metrics: list[dict[str, Any]] = []
    if reads:
        points: list[dict[str, Any]] = []
        for (skill, source), group in sorted(reads.items()):
            start_ns, time_ns = _time_bounds(group)
            attributes: dict[str, Any] = {
                "skill_registry.source": source
            }
            if skill:
                attributes["skill_registry.skill.name"] = skill
            points.append(
                _data_point(
                    attributes,
                    len(group),
                    start_ns=start_ns,
                    time_ns=time_ns,
                )
            )
        metrics.append(
            _sum_metric(
                "skill_registry.skill.reads",
                "Skill read events recorded in the lifecycle ledger.",
                "{call}",
                points,
            )
        )
    if searches:
        points = []
        for source, group in sorted(searches.items()):
            start_ns, time_ns = _time_bounds(group)
            points.append(
                _data_point(
                    {"skill_registry.source": source},
                    len(group),
                    start_ns=start_ns,
                    time_ns=time_ns,
                )
            )
        metrics.append(
            _sum_metric(
                "skill_registry.skill.searches",
                "Skill search events recorded in the lifecycle ledger.",
                "{call}",
                points,
            )
        )
    if lifecycle:
        points = []
        for (kind, source), group in sorted(lifecycle.items()):
            start_ns, time_ns = _time_bounds(group)
            points.append(
                _data_point(
                    {
                        "skill_registry.event": kind,
                        "skill_registry.source": source,
                    },
                    len(group),
                    start_ns=start_ns,
                    time_ns=time_ns,
                )
            )
        metrics.append(
            _sum_metric(
                "skill_registry.lifecycle.events",
                "Lifecycle events recorded in the ledger.",
                "{event}",
                points,
            )
        )
    return metrics


def _evaluation_metrics(
    records: Sequence[tuple[EvaluationCaseRecord, Mapping[str, str]]],
    request: OtelExportRequest,
) -> list[dict[str, Any]]:
    groups: dict[
        tuple[str, str, str, str, str, str], list[EvaluationCaseRecord]
    ] = {}
    for record, metadata in records:
        skill_name = request.skill_name or metadata.get("skill_name", "")
        harness_id = request.harness_id or metadata.get("harness_id")
        agent_name = _agent_name(record, harness_id)
        key = (
            record.model_id,
            record.config.value,
            record.task_set_id,
            record.evaluator_id,
            skill_name,
            agent_name,
        )
        groups.setdefault(key, []).append(record)
    if not groups:
        return []
    quality_points: list[dict[str, Any]] = []
    success_points: list[dict[str, Any]] = []
    request_points: list[dict[str, Any]] = []
    cost_points: list[dict[str, Any]] = []
    for key, group in sorted(groups.items()):
        (
            model_id,
            config,
            task_set_id,
            evaluator_id,
            skill_name,
            agent_name,
        ) = key
        attributes: dict[str, Any] = {
            "gen_ai.agent.name": agent_name,
            "gen_ai.request.model": model_id,
            "skill_registry.eval.config": config,
            "skill_registry.task_set.id": task_set_id,
            "skill_registry.evaluator.id": evaluator_id,
        }
        if skill_name:
            attributes["skill_registry.skill.name"] = skill_name
        time_ns = str(
            max((record.latency_ms for record in group), default=0)
            * 1_000_000
        )
        quality_points.append(
            _data_point(
                attributes,
                sum(record.quality for record in group) / len(group),
                start_ns="0",
                time_ns=time_ns,
            )
        )
        success_points.append(
            _data_point(
                attributes,
                sum(1 for record in group if record.success) / len(group),
                start_ns="0",
                time_ns=time_ns,
            )
        )
        request_points.append(
            _data_point(
                attributes,
                len(group),
                start_ns="0",
                time_ns=time_ns,
            )
        )
        cost_points.append(
            _data_point(
                attributes,
                sum(record.cost_usd for record in group),
                start_ns="0",
                time_ns=time_ns,
            )
        )
    return [
        _gauge_metric(
            "skill_registry.eval.quality",
            "Mean evaluation quality per model/config/task-set/evaluator.",
            "1",
            quality_points,
        ),
        _gauge_metric(
            "skill_registry.eval.success_rate",
            "Evaluation success rate per model/config/task-set/evaluator.",
            "1",
            success_points,
        ),
        _sum_metric(
            "skill_registry.eval.requests",
            "Evaluation cases per model/config/task-set/evaluator.",
            "{case}",
            request_points,
        ),
        _sum_metric(
            "skill_registry.eval.cost_usd",
            "Total evaluation cost in USD per model/config/task-set/evaluator.",
            "USD",
            cost_points,
        ),
    ]


def _metric_points(batches: Sequence[Mapping[str, Any]]) -> int:
    total = 0
    for batch in batches:
        for resource in batch.get("resourceMetrics", []):
            for scope in resource.get("scopeMetrics", []):
                for metric in scope.get("metrics", []):
                    for kind in ("sum", "gauge"):
                        payload = metric.get(kind)
                        if isinstance(payload, dict):
                            total += len(payload.get("dataPoints", []))
    return total


def _metrics_batches(
    request: OtelExportRequest,
) -> tuple[list[dict[str, Any]], int]:
    if request.event_log is None and request.records_dir is None:
        raise OtelExportError(
            "--source metrics requires --event-log and/or --records-dir"
        )
    batches: list[dict[str, Any]] = []
    if request.event_log is not None:
        batches.append(
            _metrics_batch(
                _event_metrics(_read_events(request)),
                request.semconv_version,
            )
        )
    if request.records_dir is not None:
        batches.append(
            _metrics_batch(
                _evaluation_metrics(_read_records(request), request),
                request.semconv_version,
            )
        )
    return batches, _metric_points(batches)


def build_batches(
    request: OtelExportRequest,
) -> tuple[list[dict[str, Any]], int]:
    """Build one ``ExportTraceServiceRequest`` batch per source item."""
    if request.source == "metrics":
        return _metrics_batches(request)
    batches: list[dict[str, Any]] = []
    source_count = 0
    if request.source == "events":
        for event in _read_events(request):
            source_count += 1
            batches.append(
                _batch(
                    [
                        event_span(
                            event,
                            include_payload=request.include_payload,
                        )
                    ],
                    request.semconv_version,
                )
            )
        return batches, source_count
    store = (
        None
        if request.trace_dir is None
        else DirectoryTraceStore(request.trace_dir)
    )
    for record, metadata in _read_records(request):
        source_count += 1
        trace_store = store
        if trace_store is None and metadata.get("trace_dir"):
            trace_store = DirectoryTraceStore(Path(metadata["trace_dir"]))
        payload = _trace_payload_for(record, trace_store)
        skill_name = request.skill_name or metadata.get("skill_name")
        harness_id = request.harness_id or metadata.get("harness_id")
        spans = evaluation_record_spans(
            record,
            payload,
            include_payload=request.include_payload,
            skill_name=skill_name,
            harness_id=harness_id,
        )
        batches.append(_batch(spans, request.semconv_version))
    return batches, source_count


def _post_batches(endpoint: str, batches: Iterable[Mapping[str, Any]]) -> int:
    posted = 0
    for batch in batches:
        body = json.dumps(
            batch, sort_keys=True, ensure_ascii=False
        ).encode("utf-8")
        request = urllib.request.Request(
            endpoint,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                response.read()
        except (urllib.error.URLError, OSError) as exc:
            raise OtelExportError(
                f"could not POST OTLP batch to {endpoint}: {exc}"
            ) from exc
        posted += 1
    return posted


def _write_output(
    output: Path,
    batches: Sequence[Mapping[str, Any]],
) -> None:
    text_output = str(output)
    if text_output == "-":
        for batch in batches:
            sys.stdout.write(
                json.dumps(batch, sort_keys=True, ensure_ascii=False)
                + "\n"
            )
        sys.stdout.flush()
        return
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.suffix == ".json":
        output.write_text(
            json.dumps(
                list(batches),
                indent=2,
                sort_keys=True,
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        return
    with output.open("w", encoding="utf-8", newline="\n") as handle:
        for batch in batches:
            handle.write(
                json.dumps(batch, sort_keys=True, ensure_ascii=False)
            )
            handle.write("\n")


def export_otel(request: OtelExportRequest) -> OtelExportResult:
    """Export events or evaluation records to OTLP/JSON."""
    batches, source_count = build_batches(request)
    if request.output is not None:
        try:
            _write_output(request.output, batches)
        except OSError as exc:
            raise OtelExportError(
                f"could not write OTLP output {request.output}: {exc}"
            ) from exc
    posted = (
        0
        if request.otlp_endpoint is None
        else _post_batches(request.otlp_endpoint, batches)
    )
    return OtelExportResult(
        source=request.source,
        batches=len(batches),
        spans=(
            0
            if request.source == "metrics"
            else sum(
                len(scope["spans"])
                for batch in batches
                for resource in batch["resourceSpans"]
                for scope in resource["scopeSpans"]
            )
        ),
        events=source_count if request.source == "events" else 0,
        records=source_count if request.source == "evaluation" else 0,
        metric_points=(
            source_count if request.source == "metrics" else 0
        ),
        posted=posted,
        output=None if request.output is None else str(request.output),
    )
