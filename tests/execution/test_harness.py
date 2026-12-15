"""Subprocess harness contract: JSON in, JSON out, fail loudly."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from skill_lifecycle.execution.harness import HarnessError, SubprocessHarness
from skill_lifecycle.execution.models import HarnessOutcome, HarnessRequest

_REQUEST = HarnessRequest(
    task_set_id="medical-qa-v3",
    task_id="c1",
    prompt="Summarize the trial.",
    model_id="claude-next",
    instructions="Core rules.",
)


def _harness(
    script: Path,
    *,
    harness_id: str | None = None,
    timeout_seconds: float = 600,
) -> SubprocessHarness:
    return SubprocessHarness(
        [sys.executable, str(script)],
        harness_id=harness_id,
        timeout_seconds=timeout_seconds,
    )


def test_parses_outcome_from_stdout(tmp_path: Path) -> None:
    script = tmp_path / "harness.py"
    script.write_text(
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        "print(json.dumps({\n"
        "  'success': True,\n"
        "  'quality': 0.9,\n"
        "  'cost_usd': 0.02,\n"
        "  'latency_ms': 15,\n"
        "  'tool_calls': 3,\n"
        "  'human_interventions': 0,\n"
        "  'trace_ref': 'trace/' + request['task_id'],\n"
        "  'trace_payload': {'task': request['task_id']},\n"
        "}))\n",
        encoding="utf-8",
    )
    harness = _harness(script, harness_id="fake", timeout_seconds=30)

    outcome = harness.run(_REQUEST)

    assert harness.harness_id == "fake"
    assert outcome.success is True
    assert outcome.quality == 0.9
    assert outcome.tool_calls == 3
    assert outcome.trace_ref == "trace/c1"
    assert outcome.trace_payload == {"task": "c1"}
    assert outcome.regression is False


def test_nonzero_exit_is_reported(tmp_path: Path) -> None:
    script = tmp_path / "harness.py"
    script.write_text(
        "import sys\nsys.stderr.write('boom')\nsys.exit(3)\n",
        encoding="utf-8",
    )
    with pytest.raises(HarnessError, match="exited 3"):
        _harness(script).run(_REQUEST)


def test_non_json_stdout_is_reported(tmp_path: Path) -> None:
    script = tmp_path / "harness.py"
    script.write_text("print('not json')\n", encoding="utf-8")

    with pytest.raises(HarnessError, match="not JSON"):
        _harness(script).run(_REQUEST)


def test_invalid_outcome_is_reported(tmp_path: Path) -> None:
    script = tmp_path / "harness.py"
    script.write_text(
        "import json\n"
        "print(json.dumps({'success': True, 'quality': 2.0, 'cost_usd': 0,\n"
        "  'latency_ms': 1, 'tool_calls': 0, 'human_interventions': 0}))\n",
        encoding="utf-8",
    )

    with pytest.raises(HarnessError, match="invalid"):
        _harness(script).run(_REQUEST)


def test_missing_command_is_reported() -> None:
    harness = SubprocessHarness(["definitely-not-a-real-harness-binary"])
    with pytest.raises(HarnessError, match="was not found"):
        harness.run(_REQUEST)


def test_command_must_not_be_empty() -> None:
    with pytest.raises(ValueError, match="non-empty"):
        SubprocessHarness([])


def test_trace_payload_requires_trace_ref() -> None:
    with pytest.raises(ValidationError, match="requires trace_ref"):
        HarnessOutcome(
            success=True,
            quality=0.9,
            cost_usd=0.1,
            latency_ms=1,
            tool_calls=0,
            human_interventions=0,
            trace_payload={"task": "c1"},
        )
