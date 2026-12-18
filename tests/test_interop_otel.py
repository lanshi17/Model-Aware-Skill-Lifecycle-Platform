"""OTLP/JSON export tests for lifecycle events and evaluation records."""

from __future__ import annotations

import hashlib
import json
import threading
import urllib.error
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from skill_registry.cli import main
from skill_registry.domain.evaluation import RunConfig
from skill_registry.events import EventKind, EventLedger, create_event
from skill_registry.execution.records import (
    EVALUATION_META_FILENAME,
    EvaluationCaseRecord,
    write_case_records,
)
from skill_registry.interop.otel import (
    OtelExportError,
    OtelExportRequest,
    _attributes,
    build_batches,
    event_span,
    export_otel,
)
from skill_registry.storage.traces import DirectoryTraceStore

_BASE = datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC)
_FIXTURES = Path(__file__).resolve().parent / "fixtures"
_HEX = set("0123456789abcdef")


def _attr_map(span: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for attribute in span["attributes"]:
        value = attribute["value"]
        if "stringValue" in value:
            result[attribute["key"]] = value["stringValue"]
        elif "intValue" in value:
            result[attribute["key"]] = int(value["intValue"])
        elif "doubleValue" in value:
            result[attribute["key"]] = value["doubleValue"]
        elif "boolValue" in value:
            result[attribute["key"]] = value["boolValue"]
    return result


def _batch_spans(batch: dict[str, Any]) -> list[dict[str, Any]]:
    resource_spans = batch["resourceSpans"]
    assert len(resource_spans) == 1
    scope_spans = resource_spans[0]["scopeSpans"]
    assert len(scope_spans) == 1
    return list(scope_spans[0]["spans"])


def _resource_attrs(batch: dict[str, Any]) -> dict[str, Any]:
    attributes = batch["resourceSpans"][0]["resource"]["attributes"]
    result: dict[str, Any] = {}
    for attribute in attributes:
        value = attribute["value"]
        result[attribute["key"]] = value.get("stringValue")
    return result


def _assert_span_schema(span: dict[str, Any]) -> None:
    assert set(span) >= {
        "traceId",
        "spanId",
        "name",
        "kind",
        "startTimeUnixNano",
        "endTimeUnixNano",
        "attributes",
        "status",
    }
    assert len(span["traceId"]) == 32
    assert set(span["traceId"]) <= _HEX
    assert len(span["spanId"]) == 16
    assert set(span["spanId"]) <= _HEX
    assert span["kind"] in {1, 3}
    assert span["startTimeUnixNano"].isdigit()
    assert span["endTimeUnixNano"].isdigit()
    assert span["status"] == {"code": 1}
    for attribute in span["attributes"]:
        assert set(attribute) == {"key", "value"}
        assert set(attribute["value"]) <= {
            "stringValue",
            "intValue",
            "doubleValue",
            "boolValue",
        }


def _assert_batch_schema(batch: dict[str, Any]) -> None:
    resource = _resource_attrs(batch)
    assert resource["service.name"] == "skill-registry"
    assert resource["skill_registry.semconv_version"] == "1.46.0"
    spans = _batch_spans(batch)
    assert spans
    for span in spans:
        _assert_span_schema(span)


def _assert_metrics_batch_schema(batch: dict[str, Any]) -> None:
    resources = batch["resourceMetrics"]
    assert len(resources) == 1
    resource = resources[0]
    attrs = resource["resource"]["attributes"]
    values = {
        item["key"]: item["value"].get("stringValue") for item in attrs
    }
    assert values["service.name"] == "skill-registry"
    assert values["skill_registry.semconv_version"] == "1.46.0"
    scopes = resource["scopeMetrics"]
    assert len(scopes) == 1
    assert scopes[0]["scope"]["name"] == "skill_registry.interop.otel"
    assert scopes[0]["metrics"]
    for metric in scopes[0]["metrics"]:
        assert set(metric) >= {"name", "unit", "description"}
        assert ("sum" in metric) != ("gauge" in metric)
        payload = metric.get("sum") or metric.get("gauge")
        assert isinstance(payload, dict)
        if "sum" in metric:
            assert payload["aggregationTemporality"] == 2
            assert payload["isMonotonic"] is True
        assert payload["dataPoints"]
        for point in payload["dataPoints"]:
            assert isinstance(point["attributes"], list)
            assert point["startTimeUnixNano"].isdigit()
            assert point["timeUnixNano"].isdigit()
            assert ("asInt" in point) != ("asDouble" in point)


def _write_event_log(tmp_path: Path) -> Path:
    path = tmp_path / "events.jsonl"
    ledger = EventLedger(path)
    ledger.append_event(
        EventKind.SKILL_READ,
        skill="alpha",
        source="mcp",
        detail="secret detail",
        device="dev-a",
        cwd="/secret/cwd",
        ts=_BASE,
    )
    ledger.append_event(
        EventKind.SKILL_SEARCH,
        source="cli",
        detail="secret query",
        data={
            "query": "secret query",
            "mode": "all",
            "top": 5,
            "usage_weight": 0.25,
            "hits": [
                {"name": "alpha", "rank": 1},
                {"name": "beta", "rank": 2},
            ],
        },
        device="dev-a",
        cwd="/secret/cwd",
        ts=_BASE + timedelta(seconds=1),
    )
    ledger.append_event(
        EventKind.CANDIDATE_PROMOTED,
        skill="alpha",
        source="cli",
        detail="promoted secret",
        data={"version": "1.2.0", "reviewer": "tester"},
        device="dev-a",
        cwd="/secret/cwd",
        ts=_BASE + timedelta(seconds=2),
    )
    return path


def test_events_export_golden_redaction_and_stable_ids(tmp_path: Path) -> None:
    event_log = _write_event_log(tmp_path)
    output = tmp_path / "events-out.jsonl"
    assert (
        main(
            [
                "export-otel",
                "--source",
                "events",
                "--event-log",
                str(event_log),
                "--output",
                str(output),
            ]
        )
        == 0
    )
    text = output.read_text(encoding="utf-8")
    assert "secret detail" not in text
    assert "secret query" not in text
    assert "promoted secret" not in text
    assert "/secret/cwd" not in text
    batches = [json.loads(line) for line in text.splitlines()]
    assert len(batches) == 3
    resource = _resource_attrs(batches[0])
    assert resource == {
        "service.name": "skill-registry",
        "skill_registry.semconv_version": "1.46.0",
    }
    read_span = _batch_spans(batches[0])[0]
    assert read_span["name"] == "skill.read"
    assert read_span["kind"] == 1
    assert len(read_span["traceId"]) == 32
    assert len(read_span["spanId"]) == 16
    assert read_span["status"] == {"code": 1}
    assert read_span["startTimeUnixNano"] == str(
        int(_BASE.timestamp() * 1_000_000_000)
    )
    assert _attr_map(read_span) == {
        "skill_registry.device": "dev-a",
        "skill_registry.event": "skill.read",
        "skill_registry.skill.name": "alpha",
        "skill_registry.source": "mcp",
    }
    search_span = _batch_spans(batches[1])[0]
    assert search_span["name"] == "skill.search"
    search_attrs = _attr_map(search_span)
    assert search_attrs["skill_registry.query.length"] == len("secret query")
    assert search_attrs["skill_registry.query.sha256"] == hashlib.sha256(
        b"secret query"
    ).hexdigest()
    assert search_attrs["skill_registry.search.hits"] == 2
    assert search_attrs["skill_registry.search.top_hit"] == "alpha"
    assert search_attrs["skill_registry.usage_weight"] == 0.25
    assert "skill_registry.detail" not in search_attrs
    lifecycle_span = _batch_spans(batches[2])[0]
    assert lifecycle_span["name"] == "skill-registry.lifecycle"
    assert _attr_map(lifecycle_span) == {
        "skill_registry.event": "candidate.promoted",
        "skill_registry.reviewer": "tester",
        "skill_registry.skill.name": "alpha",
        "skill_registry.version": "1.2.0",
    }
    assert "skill_registry.detail" not in _attr_map(lifecycle_span)
    assert "skill_registry.skill.name" not in _attr_map(search_span)

    second = tmp_path / "events-2.jsonl"
    assert (
        main(
            [
                "export-otel",
                "--source",
                "events",
                "--event-log",
                str(event_log),
                "--output",
                str(second),
            ]
        )
        == 0
    )
    assert second.read_text(encoding="utf-8") == text


def test_otlp_golden_fixtures_match_export(tmp_path: Path) -> None:
    event_log = _write_event_log(tmp_path)
    events_output = tmp_path / "events-golden.json"
    assert (
        main(
            [
                "export-otel",
                "--source",
                "events",
                "--event-log",
                str(event_log),
                "--output",
                str(events_output),
            ]
        )
        == 0
    )
    events_payload = json.loads(
        events_output.read_text(encoding="utf-8")
    )
    expected_events = json.loads(
        (_FIXTURES / "otel_events_golden.json").read_text(
            encoding="utf-8"
        )
    )
    assert events_payload == expected_events
    for batch in events_payload:
        _assert_batch_schema(batch)

    records_dir = tmp_path / "golden-records"
    trace_dir = tmp_path / "golden-traces"
    DirectoryTraceStore(trace_dir).save(
        "acp/fake/ts/c1",
        {
            "final_text": "secret final task",
            "tool_calls": [
                {"name": "read_file", "status": "completed"},
                {"name": "search", "status": "completed"},
            ],
            "usage": {"input_tokens": 10, "output_tokens": 4},
        },
    )
    write_case_records(
        {RunConfig.NEW_CORE_ADAPTER: (_record("c1"),)},
        records_dir,
        run_id="run-1",
        metadata={
            "skill_name": "medical-literature",
            "harness_id": "fake-harness",
            "trace_dir": str(trace_dir),
        },
    )
    evaluation_output = tmp_path / "evaluation-golden.json"
    assert (
        main(
            [
                "export-otel",
                "--source",
                "evaluation",
                "--records-dir",
                str(records_dir),
                "--run-id",
                "run-1",
                "--output",
                str(evaluation_output),
            ]
        )
        == 0
    )
    evaluation_payload = json.loads(
        evaluation_output.read_text(encoding="utf-8")
    )
    expected_evaluation = json.loads(
        (_FIXTURES / "otel_evaluation_golden.json").read_text(
            encoding="utf-8"
        )
    )
    assert evaluation_payload == expected_evaluation
    for batch in evaluation_payload:
        _assert_batch_schema(batch)
    parent, *tools = _batch_spans(evaluation_payload[0])
    assert parent["kind"] == 3
    assert [span["kind"] for span in tools] == [1, 1]
    assert all(
        span["parentSpanId"] == parent["spanId"] for span in tools
    )


def test_trace_usage_shape_boundaries(tmp_path: Path) -> None:
    records_dir = tmp_path / "usage-records"
    _write_records(records_dir, [_record("c1")])
    trace_dir = tmp_path / "usage-traces"
    DirectoryTraceStore(trace_dir).save(
        "acp/fake/ts/c1",
        {
            "usage": {
                "input_tokens": -1,
                "output_tokens": 2,
                "inputTokens": 5,
                "outputTokens": True,
                "cost": "0.5",
            },
            "tool_calls": "not-a-list",
        },
    )
    output = tmp_path / "usage.jsonl"
    assert (
        main(
            [
                "export-otel",
                "--source",
                "evaluation",
                "--records-dir",
                str(records_dir),
                "--trace-dir",
                str(trace_dir),
                "--output",
                str(output),
            ]
        )
        == 0
    )
    attrs = _attr_map(
        _batch_spans(
            json.loads(output.read_text(encoding="utf-8").splitlines()[0])
        )[0]
    )
    assert attrs["gen_ai.usage.input_tokens"] == 5
    assert attrs["gen_ai.usage.output_tokens"] == 2


def test_metrics_export_events_evaluation_schema_and_stability(
    tmp_path: Path,
) -> None:
    event_log = _write_event_log(tmp_path)
    records_dir = tmp_path / "metric-records"
    output = tmp_path / "metrics.json"
    write_case_records(
        {RunConfig.NEW_CORE_ADAPTER: (_record("c1"),)},
        records_dir,
        run_id="run-1",
        metadata={
            "skill_name": "medical-literature",
            "harness_id": "fake-harness",
        },
    )
    result = export_otel(
        OtelExportRequest(
            source="metrics",
            event_log=event_log,
            records_dir=records_dir,
            run_id="run-1",
            output=output,
        )
    )
    assert result.source == "metrics"
    assert result.batches == 2
    assert result.metric_points > 0
    assert result.spans == 0
    text = output.read_text(encoding="utf-8")
    assert "secret detail" not in text
    assert "secret query" not in text
    assert "promoted secret" not in text
    assert "/secret/cwd" not in text
    batches = json.loads(text)
    for batch in batches:
        _assert_metrics_batch_schema(batch)
    event_metrics = {
        metric["name"]: metric
        for metric in batches[0]["resourceMetrics"][0]["scopeMetrics"][0][
            "metrics"
        ]
    }
    assert set(event_metrics) == {
        "skill_registry.skill.reads",
        "skill_registry.skill.searches",
        "skill_registry.lifecycle.events",
    }
    read_points = event_metrics["skill_registry.skill.reads"]["sum"][
        "dataPoints"
    ]
    assert read_points[0]["asInt"] == "1"
    search_points = event_metrics["skill_registry.skill.searches"]["sum"][
        "dataPoints"
    ]
    assert search_points[0]["asInt"] == "1"
    eval_metrics = {
        metric["name"]: metric
        for metric in batches[1]["resourceMetrics"][0]["scopeMetrics"][0][
            "metrics"
        ]
    }
    assert set(eval_metrics) == {
        "skill_registry.eval.quality",
        "skill_registry.eval.success_rate",
        "skill_registry.eval.requests",
        "skill_registry.eval.cost_usd",
    }
    quality_point = eval_metrics["skill_registry.eval.quality"]["gauge"][
        "dataPoints"
    ][0]
    assert quality_point["asDouble"] == pytest.approx(0.8)
    quality_attrs = {
        item["key"]: next(iter(item["value"].values()))
        for item in quality_point["attributes"]
    }
    assert quality_attrs["gen_ai.agent.name"] == "fake-harness"
    assert quality_attrs["skill_registry.skill.name"] == "medical-literature"
    assert eval_metrics["skill_registry.eval.requests"]["sum"][
        "dataPoints"
    ][0]["asInt"] == "1"
    second = tmp_path / "metrics-2.json"
    export_otel(
        OtelExportRequest(
            source="metrics",
            event_log=event_log,
            records_dir=records_dir,
            run_id="run-1",
            output=second,
        )
    )
    assert second.read_text(encoding="utf-8") == text


def test_metrics_export_cli_boundaries_and_semconv_policy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    event_log = _write_event_log(tmp_path)
    output = tmp_path / "metrics-cli.jsonl"
    assert (
        main(
            [
                "export-otel",
                "--source",
                "metrics",
                "--event-log",
                str(event_log),
                "--output",
                str(output),
            ]
        )
        == 0
    )
    batch = json.loads(output.read_text(encoding="utf-8").splitlines()[0])
    _assert_metrics_batch_schema(batch)
    assert (
        main(
            [
                "export-otel",
                "--source",
                "events",
                "--event-log",
                str(event_log),
                "--semconv-version",
                "2.0.0",
                "--output",
                str(output),
            ]
        )
        == 1
    )
    assert "unsupported GenAI semconv version" in capsys.readouterr().err
    assert (
        main(
            [
                "export-otel",
                "--source",
                "metrics",
                "--output",
                str(output),
            ]
        )
        == 1
    )
    assert "requires --event-log and/or --records-dir" in (
        capsys.readouterr().err
    )


def test_events_include_payload_since_json_and_stdout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    event_log = _write_event_log(tmp_path)
    output = tmp_path / "payload.jsonl"
    assert (
        main(
            [
                "export-otel",
                "--source",
                "events",
                "--event-log",
                str(event_log),
                "--include-payload",
                "--output",
                str(output),
            ]
        )
        == 0
    )
    batches = [
        json.loads(line)
        for line in output.read_text(encoding="utf-8").splitlines()
    ]
    read_attrs = _attr_map(_batch_spans(batches[0])[0])
    search_attrs = _attr_map(_batch_spans(batches[1])[0])
    lifecycle_attrs = _attr_map(_batch_spans(batches[2])[0])
    assert read_attrs["skill_registry.detail"] == "secret detail"
    assert search_attrs["skill_registry.detail"] == "secret query"
    assert lifecycle_attrs["skill_registry.detail"] == "promoted secret"

    json_output = tmp_path / "events.json"
    since = (_BASE + timedelta(seconds=1)).isoformat()
    assert (
        main(
            [
                "export-otel",
                "--source",
                "events",
                "--event-log",
                str(event_log),
                "--since",
                since,
                "--output",
                str(json_output),
            ]
        )
        == 0
    )
    payload = json.loads(json_output.read_text(encoding="utf-8"))
    assert isinstance(payload, list) and len(payload) == 2
    assert _batch_spans(payload[0])[0]["name"] == "skill.search"

    assert (
        main(
            [
                "export-otel",
                "--source",
                "events",
                "--event-log",
                str(event_log),
                "--output",
                "-",
            ]
        )
        == 0
    )
    stdout = capsys.readouterr().out
    lines = [json.loads(line) for line in stdout.splitlines()]
    assert len(lines) == 3
    assert lines[0]["resourceSpans"]


def test_events_search_edge_attributes_and_direct_counts(tmp_path: Path) -> None:
    assert _attributes({"skip": None, "count": 1}) == [
        {"key": "count", "value": {"intValue": "1"}}
    ]
    empty_search = create_event(
        EventKind.SKILL_SEARCH,
        source="cli",
        detail="",
        data={"hits": ["bad", {"name": 5, "rank": "x"}]},
        device="dev",
        ts=_BASE,
    )
    span = event_span(empty_search)
    attrs = _attr_map(span)
    assert attrs["skill_registry.search.hits"] == 1
    assert attrs["skill_registry.search.top_hit"] == ""
    assert attrs["skill_registry.usage_weight"] == 0.0
    no_data = create_event(
        EventKind.SKILL_SEARCH,
        source="cli",
        detail="q",
        data={},
        device="dev",
        ts=_BASE,
    )
    assert _attr_map(event_span(no_data))["skill_registry.search.hits"] == 0
    bad_weight = create_event(
        EventKind.SKILL_SEARCH,
        source="cli",
        detail="q",
        data={"hits": [{"name": "x", "rank": 1}], "usage_weight": "bad"},
        device="dev",
        ts=_BASE,
    )
    assert _attr_map(event_span(bad_weight))["skill_registry.usage_weight"] == 0.0
    no_reviewer = create_event(
        EventKind.SKILL_RETIRED,
        skill="alpha",
        source="cli",
        detail="retire secret",
        data={"version": 123, "reviewer": ""},
        device="dev",
        ts=_BASE,
    )
    attrs = _attr_map(
        event_span(
            create_event(
                EventKind.SKILL_RETIRED,
                source="cli",
                detail="retire secret",
                data={},
                device="dev",
                ts=_BASE,
            )
        )
    )
    assert "skill_registry.skill.name" not in attrs
    assert "skill_registry.version" not in attrs
    assert "skill_registry.reviewer" not in attrs
    assert "skill_registry.version" not in _attr_map(event_span(no_reviewer))

    event_log = _write_event_log(tmp_path)
    result = export_otel(
        OtelExportRequest(
            source="events",
            event_log=event_log,
        )
    )
    assert result.batches == 3
    assert result.spans == 3
    assert result.events == 3
    assert result.records == 0
    assert result.posted == 0
    assert result.output is None
    batches, count = build_batches(
        OtelExportRequest(source="events", event_log=event_log)
    )
    assert count == 3 and len(batches) == 3
    missing = event_log.parent / "missing.jsonl"
    result = export_otel(
        OtelExportRequest(source="events", event_log=missing)
    )
    assert result.batches == 0


def test_events_validation_errors(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "out.jsonl"
    event_log = _write_event_log(tmp_path)
    monkeypatch.setenv("SKILL_REGISTRY_EVENTS", str(event_log))
    default_output = tmp_path / "default-events.jsonl"
    assert (
        main(
            [
                "export-otel",
                "--source",
                "events",
                "--output",
                str(default_output),
            ]
        )
        == 0
    )
    assert len(default_output.read_text(encoding="utf-8").splitlines()) == 3
    monkeypatch.setenv("SKILL_REGISTRY_EVENTS", "off")
    assert (
        main(
            [
                "export-otel",
                "--source",
                "events",
                "--output",
                str(output),
            ]
        )
        == 1
    )
    assert "disabled" in capsys.readouterr().err
    assert (
        main(
            [
                "export-otel",
                "--source",
                "events",
                "--event-log",
                str(event_log),
                "--since",
                "not-a-date",
                "--output",
                str(output),
            ]
        )
        == 1
    )
    assert "invalid --since" in capsys.readouterr().err
    bad_output = tmp_path / "directory-output"
    bad_output.mkdir()
    assert (
        main(
            [
                "export-otel",
                "--source",
                "events",
                "--event-log",
                str(_write_event_log(tmp_path)),
                "--output",
                str(bad_output),
            ]
        )
        == 1
    )
    assert "could not write OTLP output" in capsys.readouterr().err


def test_events_otlp_endpoint_post_and_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    received: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            received.append(
                {
                    "path": self.path,
                    "content_type": self.headers.get("Content-Type"),
                    "payload": json.loads(body),
                }
            )
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        endpoint = f"http://127.0.0.1:{server.server_port}/v1/traces"
        result = export_otel(
            OtelExportRequest(
                source="events",
                event_log=_write_event_log(tmp_path),
                otlp_endpoint=endpoint,
            )
        )
    finally:
        server.shutdown()
        server.server_close()
    assert result.posted == 3
    assert len(received) == 3
    assert all(
        item["path"] == "/v1/traces"
        and item["content_type"] == "application/json"
        and item["payload"]["resourceSpans"]
        for item in received
    )

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise urllib.error.URLError("down")

    monkeypatch.setattr("urllib.request.urlopen", boom)
    with pytest.raises(OtelExportError, match="could not POST"):
        export_otel(
            OtelExportRequest(
                source="events",
                event_log=_write_event_log(tmp_path),
                otlp_endpoint="http://127.0.0.1:1/v1/traces",
            )
        )


def test_evaluation_otlp_endpoint_post_and_collector_error(
    tmp_path: Path,
) -> None:
    records_dir = tmp_path / "records"
    trace_dir = tmp_path / "traces"
    DirectoryTraceStore(trace_dir).save(
        "acp/fake/ts/c1",
        {"tool_calls": [{"name": "read_file", "status": "completed"}],
         "usage": {"input_tokens": 1, "output_tokens": 2}},
    )
    _write_records(records_dir, [_record("c1")])
    received: list[dict[str, Any]] = []
    status = {"code": 200}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            received.append(json.loads(body))
            self.send_response(status["code"])
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, fmt: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        endpoint = f"http://127.0.0.1:{server.server_port}/v1/traces"
        output = tmp_path / "evaluation-otlp.jsonl"
        result = export_otel(
            OtelExportRequest(
                source="evaluation",
                records_dir=records_dir,
                trace_dir=trace_dir,
                output=output,
                otlp_endpoint=endpoint,
            )
        )
        assert result.posted == 1
        assert len(received) == 1
        written = [
            json.loads(line)
            for line in output.read_text(encoding="utf-8").splitlines()
        ]
        assert received == written
        _assert_batch_schema(received[0])
        status["code"] = 500
        with pytest.raises(OtelExportError, match="could not POST"):
            export_otel(
                OtelExportRequest(
                    source="evaluation",
                    records_dir=records_dir,
                    trace_dir=trace_dir,
                    otlp_endpoint=endpoint,
                )
            )
    finally:
        server.shutdown()
        server.server_close()


def _record(
    case_id: str = "c1",
    *,
    trace_ref: str | None = "acp/fake/ts/c1",
    config: RunConfig = RunConfig.NEW_CORE_ADAPTER,
    quality: float = 0.8,
) -> EvaluationCaseRecord:
    return EvaluationCaseRecord(
        task_set_id="ts",
        evaluator_id="ev",
        model_id="model-x",
        config=config,
        asset_version="1.0.0",
        workflow_version=None,
        case_id=case_id,
        success=True,
        quality=quality,
        cost_usd=0.01,
        latency_ms=25,
        tool_calls=2,
        human_interventions=0,
        regression=False,
        safety_violation=False,
        trace_ref=trace_ref,
        artifact_ref="traces/up/x",
        run_id="run-1",
        comparison_id="old->new",
        old_model_id="old",
        new_model_id="new",
    )


def _write_records(
    records_dir: Path,
    records: list[EvaluationCaseRecord],
    *,
    run_id: str = "run-1",
    filename: str = "new-model+core-adapter.jsonl",
) -> Path:
    run_dir = records_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    path = run_dir / filename
    path.write_text(
        "".join(record.model_dump_json() + "\n" for record in records),
        encoding="utf-8",
    )
    return path


def test_evaluation_export_with_trace_payload_and_redaction(
    tmp_path: Path,
) -> None:
    records_dir = tmp_path / "records"
    _write_records(
        records_dir,
        [_record("c1"), _record("c2", trace_ref=None, quality=0.5)],
    )
    trace_dir = tmp_path / "traces"
    store = DirectoryTraceStore(trace_dir)
    store.save(
        "acp/fake/ts/c1",
        {
            "final_text": "secret final task",
            "tool_calls": [
                {"name": "read_file", "status": "completed"},
                {"name": "search", "status": "completed"},
            ],
            "usage": {"input_tokens": 10, "output_tokens": 4},
        },
    )
    output = tmp_path / "evaluation.json"
    assert (
        main(
            [
                "export-otel",
                "--source",
                "evaluation",
                "--records-dir",
                str(records_dir),
                "--run-id",
                "run-1",
                "--trace-dir",
                str(trace_dir),
                "--output",
                str(output),
            ]
        )
        == 0
    )
    text = output.read_text(encoding="utf-8")
    assert "secret final task" not in text
    batches = json.loads(text)
    assert len(batches) == 2
    first_spans = _batch_spans(batches[0])
    assert len(first_spans) == 3
    parent = first_spans[0]
    assert parent["name"] == "invoke_agent fake"
    assert parent["kind"] == 3
    assert parent["startTimeUnixNano"] == "0"
    assert parent["endTimeUnixNano"] == str(25 * 1_000_000)
    assert len(parent["traceId"]) == 32
    attrs = _attr_map(parent)
    assert attrs["gen_ai.operation.name"] == "invoke_agent"
    assert attrs["gen_ai.agent.name"] == "fake"
    assert attrs["gen_ai.request.model"] == "model-x"
    assert attrs["skill_registry.task_set.id"] == "ts"
    assert attrs["skill_registry.evaluator.id"] == "ev"
    assert attrs["skill_registry.skill.version"] == "1.0.0"
    assert attrs["skill_registry.eval.config"] == "new-model+core-adapter"
    assert attrs["skill_registry.eval.case.id"] == "c1"
    assert attrs["skill_registry.eval.run.id"] == "run-1"
    assert attrs["skill_registry.eval.success"] is True
    assert attrs["skill_registry.eval.quality"] == 0.8
    assert attrs["skill_registry.eval.cost_usd"] == 0.01
    assert attrs["skill_registry.eval.latency_ms"] == 25
    assert attrs["skill_registry.eval.tool_calls"] == 2
    assert attrs["skill_registry.eval.human_interventions"] == 0
    assert attrs["skill_registry.eval.regression"] is False
    assert attrs["skill_registry.eval.safety_violation"] is False
    assert attrs["gen_ai.usage.input_tokens"] == 10
    assert attrs["gen_ai.usage.output_tokens"] == 4
    assert "skill_registry.final_text" not in attrs
    tool_spans = first_spans[1:]
    assert [span["name"] for span in tool_spans] == [
        "execute_tool read_file",
        "execute_tool search",
    ]
    tool_attrs = _attr_map(tool_spans[0])
    assert tool_attrs == {
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": "read_file",
    }
    assert tool_spans[0]["kind"] == 1
    assert tool_spans[0]["parentSpanId"] == parent["spanId"]
    assert tool_spans[0]["traceId"] == parent["traceId"]
    assert len(tool_spans[0]["spanId"]) == 16
    second_spans = _batch_spans(batches[1])
    assert len(second_spans) == 1
    assert _attr_map(second_spans[0])["skill_registry.eval.quality"] == 0.5
    assert _attr_map(second_spans[0])["gen_ai.agent.name"] == "model-x"

    second_output = tmp_path / "evaluation-2.json"
    assert (
        main(
            [
                "export-otel",
                "--source",
                "evaluation",
                "--records-dir",
                str(records_dir),
                "--run-id",
                "run-1",
                "--trace-dir",
                str(trace_dir),
                "--output",
                str(second_output),
            ]
        )
        == 0
    )
    assert second_output.read_text(encoding="utf-8") == text


def test_evaluation_export_reads_run_metadata_and_trace_dir(
    tmp_path: Path,
) -> None:
    records_dir = tmp_path / "records"
    trace_dir = tmp_path / "traces"
    DirectoryTraceStore(trace_dir).save(
        "acp/sidecar/ts/c1",
        {
            "tool_calls": [{"name": "read_file", "status": "completed"}],
            "usage": {"input_tokens": 3, "output_tokens": 2},
        },
    )
    record = _record("c1", trace_ref="acp/sidecar/ts/c1").model_copy(
        update={"run_id": "run-meta"}
    )
    run_dir = write_case_records(
        {RunConfig.NEW_CORE_ADAPTER: (record,)},
        records_dir,
        run_id="run-meta",
        metadata={
            "skill_name": "medical-literature",
            "harness_id": "sidecar-harness",
            "trace_dir": str(trace_dir),
        },
    )
    assert (run_dir / EVALUATION_META_FILENAME).is_file()
    output = tmp_path / "meta-out.jsonl"
    assert (
        main(
            [
                "export-otel",
                "--source",
                "evaluation",
                "--records-dir",
                str(records_dir),
                "--run-id",
                "run-meta",
                "--output",
                str(output),
            ]
        )
        == 0
    )
    spans = _batch_spans(
        json.loads(output.read_text(encoding="utf-8").splitlines()[0])
    )
    assert [span["name"] for span in spans] == [
        "invoke_agent sidecar-harness",
        "execute_tool read_file",
    ]
    attrs = _attr_map(spans[0])
    assert attrs["gen_ai.agent.name"] == "sidecar-harness"
    assert attrs["skill_registry.skill.name"] == "medical-literature"
    assert attrs["skill_registry.skill.version"] == "1.0.0"
    assert attrs["gen_ai.usage.input_tokens"] == 3
    assert attrs["gen_ai.usage.output_tokens"] == 2


def test_evaluation_export_cli_overrides_metadata(tmp_path: Path) -> None:
    records_dir = tmp_path / "records"
    _write_records(records_dir, [_record("c1")])
    output = tmp_path / "override.jsonl"
    assert (
        main(
            [
                "export-otel",
                "--source",
                "evaluation",
                "--records-dir",
                str(records_dir),
                "--run-id",
                "run-1",
                "--skill-name",
                "override-skill",
                "--harness-id",
                "override-harness",
                "--output",
                str(output),
            ]
        )
        == 0
    )
    attrs = _attr_map(
        _batch_spans(
            json.loads(output.read_text(encoding="utf-8").splitlines()[0])
        )[0]
    )
    assert attrs["gen_ai.agent.name"] == "override-harness"
    assert attrs["skill_registry.skill.name"] == "override-skill"


def test_evaluation_export_rejects_corrupt_metadata(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    records_dir = tmp_path / "records"
    _write_records(records_dir, [_record("c1")])
    meta_path = records_dir / "run-1" / EVALUATION_META_FILENAME
    output = tmp_path / "out.jsonl"
    for content in ("{not json", "[]", '{"skill_name": 1}'):
        meta_path.write_text(content, encoding="utf-8")
        assert (
            main(
                [
                    "export-otel",
                    "--source",
                    "evaluation",
                    "--records-dir",
                    str(records_dir),
                    "--run-id",
                    "run-1",
                    "--output",
                    str(output),
                ]
            )
            == 1
        )
        assert "metadata" in capsys.readouterr().err


def test_evaluation_include_payload_and_discovery_layouts(
    tmp_path: Path,
) -> None:
    records_dir = tmp_path / "records"
    _write_records(records_dir, [_record("c1")])
    trace_dir = tmp_path / "traces"
    DirectoryTraceStore(trace_dir).save(
        "acp/fake/ts/c1",
        {"final_text": "visible payload", "tool_calls": "not-a-list"},
    )
    output = tmp_path / "out.jsonl"
    assert (
        main(
            [
                "export-otel",
                "--source",
                "evaluation",
                "--records-dir",
                str(records_dir),
                "--trace-dir",
                str(trace_dir),
                "--include-payload",
                "--output",
                str(output),
            ]
        )
        == 0
    )
    batch = json.loads(output.read_text(encoding="utf-8").splitlines()[0])
    spans = _batch_spans(batch)
    assert len(spans) == 1
    attrs = _attr_map(spans[0])
    assert attrs["skill_registry.final_text"] == "visible payload"
    assert "workflow.version" not in attrs

    direct_dir = tmp_path / "direct"
    direct_dir.mkdir()
    (direct_dir / "a.jsonl").write_text(
        "\n" + _record("c9").model_dump_json() + "\n\n",
        encoding="utf-8",
    )
    direct_out = tmp_path / "direct.jsonl"
    assert (
        main(
            [
                "export-otel",
                "--source",
                "evaluation",
                "--records-dir",
                str(direct_dir),
                "--output",
                str(direct_out),
            ]
        )
        == 0
    )
    batches, count = build_batches(
        OtelExportRequest(source="evaluation", records_dir=direct_dir)
    )
    assert count == 1 and len(batches) == 1

    nested = tmp_path / "nested"
    _write_records(nested, [_record("c10")], run_id="run-2")
    result = export_otel(
        OtelExportRequest(
            source="evaluation",
            records_dir=nested,
            trace_dir=tmp_path / "no-traces",
        )
    )
    assert result.records == 1
    assert result.spans == 1
    assert result.output is None

    # A record can carry a workflow version.
    workflow_record = _record("c11").model_copy(
        update={"workflow_version": "2.0.0"}
    )
    WorkflowDir = tmp_path / "workflow-records"
    _write_records(WorkflowDir, [workflow_record], run_id="run-3")
    result = export_otel(
        OtelExportRequest(
            source="evaluation",
            records_dir=WorkflowDir,
            run_id="run-3",
        )
    )
    batches, _ = build_batches(
        OtelExportRequest(
            source="evaluation",
            records_dir=WorkflowDir,
            run_id="run-3",
        )
    )
    spans = _batch_spans(batches[0])
    assert (
        _attr_map(spans[0])["skill_registry.workflow.version"] == "2.0.0"
    )
    assert result.batches == 1

    extra_dir = tmp_path / "extra"
    _write_records(
        extra_dir,
        [_record("c12", trace_ref="acp/fake/ts/c12")],
        run_id="run-4",
    )
    extra_trace = tmp_path / "extra-traces"
    DirectoryTraceStore(extra_trace).save(
        "acp/fake/ts/c12",
        {
            "usage": {
                "inputTokens": 5,
                "outputTokens": True,
                "extra": 1,
            },
            "tool_calls": ["plain-tool"],
        },
    )
    extra_out = tmp_path / "extra-out.jsonl"
    assert (
        main(
            [
                "export-otel",
                "--source",
                "evaluation",
                "--records-dir",
                str(extra_dir),
                "--run-id",
                "run-4",
                "--trace-dir",
                str(extra_trace),
                "--include-payload",
                "--output",
                str(extra_out),
            ]
        )
        == 0
    )
    extra_batch = json.loads(
        extra_out.read_text(encoding="utf-8").splitlines()[0]
    )
    extra_spans = _batch_spans(extra_batch)
    assert len(extra_spans) == 2
    assert extra_spans[1]["name"] == "execute_tool plain-tool"
    extra_attrs = _attr_map(extra_spans[0])
    assert extra_attrs["gen_ai.usage.input_tokens"] == 5
    assert "gen_ai.usage.output_tokens" not in extra_attrs

    no_versions = _record("c13").model_copy(
        update={"asset_version": None, "trace_ref": None}
    )
    no_version_dir = tmp_path / "no-version"
    _write_records(no_version_dir, [no_versions], run_id="run-5")
    no_version_batches, _ = build_batches(
        OtelExportRequest(
            source="evaluation",
            records_dir=no_version_dir,
            run_id="run-5",
            include_payload=True,
        )
    )
    no_version_attrs = _attr_map(
        _batch_spans(no_version_batches[0])[0]
    )
    assert "skill_registry.skill.version" not in no_version_attrs
    assert "skill_registry.final_text" not in no_version_attrs


def test_evaluation_validation_and_trace_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    output = tmp_path / "out.jsonl"
    assert (
        main(
            [
                "export-otel",
                "--source",
                "evaluation",
                "--output",
                str(output),
            ]
        )
        == 1
    )
    assert "--records-dir is required" in capsys.readouterr().err
    assert (
        main(
            [
                "export-otel",
                "--source",
                "evaluation",
                "--records-dir",
                str(tmp_path / "missing"),
                "--output",
                str(output),
            ]
        )
        == 1
    )
    assert "does not exist" in capsys.readouterr().err
    unreadable_dir = tmp_path / "unreadable"
    (unreadable_dir / "file.jsonl").mkdir(parents=True)
    assert (
        main(
            [
                "export-otel",
                "--source",
                "evaluation",
                "--records-dir",
                str(unreadable_dir),
                "--output",
                str(output),
            ]
        )
        == 1
    )
    assert "could not read records file" in capsys.readouterr().err
    records_dir = tmp_path / "records"
    _write_records(records_dir, [_record("c1")])
    assert (
        main(
            [
                "export-otel",
                "--source",
                "evaluation",
                "--records-dir",
                str(records_dir),
                "--run-id",
                "../bad",
                "--output",
                str(output),
            ]
        )
        == 1
    )
    assert "run id" in capsys.readouterr().err
    assert (
        main(
            [
                "export-otel",
                "--source",
                "evaluation",
                "--records-dir",
                str(records_dir),
                "--run-id",
                "missing-run",
                "--output",
                str(output),
            ]
        )
        == 1
    )
    assert "run directory" in capsys.readouterr().err
    invalid_dir = tmp_path / "invalid"
    invalid_dir.mkdir()
    (invalid_dir / "bad.jsonl").write_text("{not json}\n", encoding="utf-8")
    assert (
        main(
            [
                "export-otel",
                "--source",
                "evaluation",
                "--records-dir",
                str(invalid_dir),
                "--output",
                str(output),
            ]
        )
        == 1
    )
    assert "not a valid evaluation record" in capsys.readouterr().err
    (invalid_dir / "bad.jsonl").write_text('{"task_set_id": "ts"}\n', encoding="utf-8")
    assert (
        main(
            [
                "export-otel",
                "--source",
                "evaluation",
                "--records-dir",
                str(invalid_dir),
                "--output",
                str(output),
            ]
        )
        == 1
    )
    assert "not a valid evaluation record" in capsys.readouterr().err

    trace_dir = tmp_path / "traces"
    corrupt = trace_dir / "acp" / "fake" / "ts" / "c1.json"
    corrupt.parent.mkdir(parents=True, exist_ok=True)
    corrupt.write_text("not-json", encoding="utf-8")
    assert (
        main(
            [
                "export-otel",
                "--source",
                "evaluation",
                "--records-dir",
                str(records_dir),
                "--trace-dir",
                str(trace_dir),
                "--output",
                str(output),
            ]
        )
        == 1
    )
    assert "not valid JSON" in capsys.readouterr().err
    assert (
        main(
            [
                "export-otel",
                "--source",
                "evaluation",
                "--records-dir",
                str(tmp_path / "unreadable-missing"),
                "--output",
                str(output),
            ]
        )
        == 1
    )
    assert "does not exist" in capsys.readouterr().err
