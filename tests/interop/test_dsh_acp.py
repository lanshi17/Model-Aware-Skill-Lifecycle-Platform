"""Real DSH ACP runtime integration tests using a local mock provider."""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from skill_registry.cli import main
from skill_registry.execution.harness import HarnessError
from skill_registry.execution.models import HarnessRequest
from skill_registry.interop.acp_harness import (
    AcpHarness,
    Grader,
    PermissionPolicy,
)
from tests.interop.dsh_support import (
    DshMockProvider,
    mock_provider_factory,
)

pytestmark = pytest.mark.dsh_acp

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
_GRADER = _FIXTURES / "deterministic_grader.py"


def _grader() -> Grader:
    return Grader((sys.executable, str(_GRADER)))


@pytest.fixture
def dsh_mock_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[..., DshMockProvider]]:
    with mock_provider_factory(tmp_path, monkeypatch) as factory:
        yield factory


def _request(workdir: Path) -> HarnessRequest:
    return HarnessRequest(
        task_set_id="dsh-real-smoke",
        task_id="case-1",
        prompt="Run the requested command.",
        model_id="mock-model",
    )


def _tool_arguments() -> dict[str, Any]:
    return {
        "command": "printf hi",
        "description": "run escalated integration command",
        "sandbox_permissions": "danger-full-access",
        "justification": "verify ACP permission policy handling",
    }


def test_real_dsh_acp_tool_call_and_permission_policies(
    dsh_mock_provider: Callable[..., DshMockProvider],
) -> None:
    provider = dsh_mock_provider(
        mode="tool", tool_arguments=_tool_arguments()
    )
    deny = AcpHarness(
        provider.command(),
        harness_id="dsh-acp",
        timeout_seconds=60,
        grader=_grader(),
        working_directory=provider.workdir,
        permission_policy=PermissionPolicy.DENY,
    )
    denied = deny.run(_request(provider.workdir))
    assert denied.success is True
    assert denied.tool_calls == 1
    assert denied.trace_payload is not None
    assert denied.trace_payload["tool_calls"] == [
        {"name": "bash", "status": "failed"}
    ]
    assert denied.trace_payload["permission_denials"] == 1
    assert denied.trace_payload["permission_allowances"] == 0
    usage = denied.trace_payload["usage"]
    assert isinstance(usage, dict) and usage

    allow = AcpHarness(
        provider.command(),
        harness_id="dsh-acp",
        timeout_seconds=60,
        grader=_grader(),
        working_directory=provider.workdir,
        permission_policy=PermissionPolicy.ALLOW_SESSION,
    )
    allowed = allow.run(_request(provider.workdir))
    assert allowed.success is True
    assert allowed.tool_calls == 1
    assert allowed.trace_payload is not None
    assert allowed.trace_payload["tool_calls"] == [
        {"name": "bash", "status": "completed"}
    ]
    assert allowed.trace_payload["permission_denials"] == 0
    assert allowed.trace_payload["permission_allowances"] == 1

    requests = [
        json.loads(line)
        for line in provider.request_log.read_text(
            encoding="utf-8"
        ).splitlines()
    ]
    tool_results = [
        str(message.get("content"))
        for request in requests
        for message in request.get("messages", [])
        if isinstance(message, dict) and message.get("role") == "tool"
    ]
    assert any("rejected escalating" in item for item in tool_results)
    assert "hi" in tool_results


def test_real_dsh_acp_timeout_cancels_and_reaps_process(
    dsh_mock_provider: Callable[..., DshMockProvider],
) -> None:
    provider = dsh_mock_provider(mode="text", delay_ms=5000)
    harness = AcpHarness(
        provider.command(),
        harness_id="dsh-acp",
        timeout_seconds=0.3,
        grader=_grader(),
        working_directory=provider.workdir,
    )
    started = time.monotonic()
    with pytest.raises(HarnessError, match="timed out"):
        harness.run(_request(provider.workdir))
    assert time.monotonic() - started < 5
    time.sleep(0.2)
    probe = subprocess.run(
        ["pgrep", "-f", str(provider.patch_path)],
        capture_output=True,
        text=True,
    )
    assert probe.returncode != 0


def _write_evaluate_inputs(root: Path) -> dict[str, Path]:
    skill_dir = root / "medical-literature"
    adapter = skill_dir / "adapters" / "claude-next"
    adapter.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: medical-literature\n"
        "description: Search and grade medical literature.\n"
        "---\n"
        "# Instructions\n\nCore rules.\n",
        encoding="utf-8",
    )
    (adapter / "SKILL.md").write_text(
        "---\n"
        "name: claude-next\n"
        "description: Adapter guidance.\n"
        "---\n"
        "Adapter rules.\n",
        encoding="utf-8",
    )
    task_set = root / "medical-qa-v3"
    task_set.mkdir(parents=True)
    (task_set / "evaluator.json").write_text(
        '{"evaluator_id": "grader-v1"}', encoding="utf-8"
    )
    (task_set / "cases.json").write_text(
        json.dumps(
            {"cases": [{"id": "c1", "prompt": "Reply with exactly: READY"}]}
        ),
        encoding="utf-8",
    )
    old_model = root / "old-model.json"
    old_model.write_text(
        json.dumps(
            {
                "model_id": "mock-prev",
                "provider": "mock",
                "display_name": "Mock Prev",
                "context_window": 8192,
                "max_output_tokens": 1024,
            }
        ),
        encoding="utf-8",
    )
    new_model = root / "new-model.json"
    new_model.write_text(
        json.dumps(
            {
                "model_id": "mock-next",
                "provider": "mock",
                "display_name": "Mock Next",
                "context_window": 8192,
                "max_output_tokens": 1024,
                "adapter_key": "claude-next",
            }
        ),
        encoding="utf-8",
    )
    workflow = root / "workflow.json"
    workflow.write_text(
        json.dumps(
            {
                "name": "review-pipeline",
                "steps": [{"step_id": "grade", "prompt": "Grade evidence."}],
            }
        ),
        encoding="utf-8",
    )
    legacy = root / "legacy.txt"
    legacy.write_text("LEGACY RULES.\n", encoding="utf-8")
    return {
        "skill_dir": skill_dir,
        "task_set": task_set,
        "old_model": old_model,
        "new_model": new_model,
        "workflow": workflow,
        "legacy": legacy,
    }


def test_real_dsh_acp_evaluate_to_ingest_report_compare(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    dsh_mock_provider: Callable[..., DshMockProvider],
) -> None:
    provider = dsh_mock_provider(mode="text", final_text="READY")
    inputs = _write_evaluate_inputs(tmp_path / "inputs")
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    records_dir = artifact_dir / "records"
    trace_dir = artifact_dir / "traces"
    output = artifact_dir / "comparison.json"
    grader_command = f"{sys.executable} {_GRADER}"
    assert (
        main(
            [
                "evaluate",
                "--skill-dir",
                str(inputs["skill_dir"]),
                "--task-set",
                str(inputs["task_set"]),
                "--old-model",
                str(inputs["old_model"]),
                "--new-model",
                str(inputs["new_model"]),
                "--version",
                "1.2.0",
                "--legacy-file",
                str(inputs["legacy"]),
                "--artifact-prefix",
                "traces/upgrade",
                "--harness-protocol",
                "acp",
                "--harness-command",
                shlex.join(provider.command()),
                "--harness-id",
                "dsh-acp-real",
                "--grader-command",
                grader_command,
                "--grader-timeout",
                "30",
                "--timeout",
                "60",
                "--workflow",
                str(inputs["workflow"]),
                "--workflow-version",
                "2.0.0",
                "--output",
                str(output),
                "--records-dir",
                str(records_dir),
                "--run-id",
                "dsh-acp-real",
                "--trace-dir",
                str(trace_dir),
            ]
        )
        == 0
    )
    capsys.readouterr()
    meta = json.loads(
        (records_dir / "dsh-acp-real" / "evaluation.meta").read_text(
            encoding="utf-8"
        )
    )
    assert meta["skill_name"] == "medical-literature"
    assert meta["harness_id"] == "dsh-acp-real"
    trace_files = sorted(trace_dir.rglob("*.json"))
    assert len(trace_files) == 6
    record_rows = [
        json.loads(line)
        for path in sorted((records_dir / "dsh-acp-real").glob("*.jsonl"))
        for line in path.read_text(encoding="utf-8").splitlines()
    ]
    assert len(record_rows) == 6
    assert len({row["trace_ref"] for row in record_rows}) == 6
    assert all(row["quality"] == pytest.approx(0.9) for row in record_rows)

    analysis_db = tmp_path / "analysis.db"
    assert (
        main(
            [
                "ingest",
                str(artifact_dir),
                "--database",
                str(analysis_db),
                "--json",
            ]
        )
        == 0
    )
    ingest_payload = json.loads(capsys.readouterr().out)
    assert ingest_payload["case_records"]["accepted"] == 6
    assert ingest_payload["summary_runs"]["accepted"] == 6
    assert ingest_payload["case_records"]["quarantined"] == 0
    assert ingest_payload["summary_runs"]["quarantined"] == 0

    report_dir = tmp_path / "report"
    assert (
        main(
            [
                "report",
                str(analysis_db),
                "--output-dir",
                str(report_dir),
                "--seed",
                "7",
                "--bootstrap",
                "20",
                "--sensitivity-bootstrap",
                "5",
            ]
        )
        == 0
    )
    assert (report_dir / "report.md").is_file()
    assert (report_dir / "lift.csv").is_file()
    assert (report_dir / "case-facts.csv").is_file()
    assert "new-model+core-adapter" in (
        report_dir / "report.md"
    ).read_text(encoding="utf-8")

    compare_dir = tmp_path / "compare"
    assert (
        main(
            [
                "compare",
                str(analysis_db),
                "--output-dir",
                str(compare_dir),
                "--seed",
                "7",
                "--bootstrap",
                "20",
            ]
        )
        == 0
    )
    assert (compare_dir / "model-comparisons.csv").is_file()
    assert (compare_dir / "model-comparison-by-task-set.csv").is_file()
