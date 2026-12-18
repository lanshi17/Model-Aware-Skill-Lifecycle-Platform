"""ACP harness and CLI integration tests using a fake stdlib agent."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from skill_registry.cli import main
from skill_registry.execution.harness import HarnessError
from skill_registry.execution.models import HarnessRequest
from skill_registry.execution.upgrade import ExecutionError
from skill_registry.interop.acp_harness import (
    AcpHarness,
    Grader,
    GraderRequest,
    GraderVerdict,
    MultiGrader,
    PermissionPolicy,
)

_FIXTURES = Path(__file__).resolve().parent / "fixtures"
_AGENT = _FIXTURES / "fake_acp_agent.py"
_GRADER = _FIXTURES / "deterministic_grader.py"


def _agent_command(mode: str) -> tuple[str, ...]:
    return (sys.executable, str(_AGENT), "--mode", mode)


def _grader() -> Grader:
    return Grader((sys.executable, str(_GRADER)))


def _request(workdir: Path | None = None) -> HarnessRequest:
    return HarnessRequest(
        task_set_id="task-set-1",
        task_id="case-1",
        prompt="Do the task.",
        model_id="model-a",
        instructions="Use the skill.",
        workdir=None if workdir is None else str(workdir),
        metadata={"tag": "one"},
    )


def test_grader_subprocess_contract_and_errors(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        Grader(())
    with pytest.raises(ValueError):
        Grader(("python",), timeout_seconds=0)
    valid = Grader(
        (sys.executable, str(_GRADER)),
        timeout_seconds=10,
        working_directory=tmp_path,
    )
    assert valid.command[1] == str(_GRADER)
    request = GraderRequest.model_validate(
        {
            "request": _request(tmp_path).model_dump(mode="json"),
            "acp": {
                "stop_reason": "end_turn",
                "final_text": "done",
                "tool_calls": [],
                "usage": {},
                "duration_ms": 5,
            },
        }
    )
    verdict = valid.grade(request)
    assert isinstance(verdict, GraderVerdict)
    assert verdict.success is True
    assert verdict.quality == 0.9

    with pytest.raises(HarnessError, match="was not found"):
        Grader((str(tmp_path / "missing-grader"),)).grade(request)
    with pytest.raises(HarnessError, match="exceeded"):
        Grader(
            (sys.executable, "-c", "import time; time.sleep(2)"),
            timeout_seconds=0.05,
        ).grade(request)
    with pytest.raises(HarnessError, match="exited 2"):
        Grader(
            (
                sys.executable,
                "-c",
                "import sys; sys.stderr.write('bad'); sys.exit(2)",
            )
        ).grade(request)
    with pytest.raises(HarnessError, match="printed nothing"):
        Grader((sys.executable, "-c", "pass")).grade(request)
    with pytest.raises(HarnessError, match="not JSON"):
        Grader((sys.executable, "-c", "print('nope')")).grade(request)
    with pytest.raises(HarnessError, match="must be an object"):
        Grader((sys.executable, "-c", "print('[1]')")).grade(request)
    with pytest.raises(HarnessError, match="verdict"):
        Grader(
            (
                sys.executable,
                "-c",
                "import json; print(json.dumps({'success': True, 'quality': 2}))",
            )
        ).grade(request)


def test_multi_grader_aggregation_contract(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        MultiGrader([])
    request = GraderRequest.model_validate(
        {
            "request": _request(tmp_path).model_dump(mode="json"),
            "acp": {
                "stop_reason": "end_turn",
                "final_text": "done",
                "tool_calls": [],
                "usage": {},
                "duration_ms": 5,
            },
        }
    )

    class _Dummy:
        def __init__(self, verdict: GraderVerdict) -> None:
            self._verdict = verdict
            self.calls = 0

        def grade(self, request: GraderRequest) -> GraderVerdict:
            del request
            self.calls += 1
            return self._verdict

    first = _Dummy(
        GraderVerdict(
            success=True,
            quality=0.9,
            cost_usd=0.02,
            reason="first",
        )
    )
    second = _Dummy(
        GraderVerdict(
            success=False,
            quality=0.5,
            regression=True,
            safety_violation=True,
            cost_usd=0.03,
            reason="second",
        )
    )
    combined = MultiGrader((first, second)).grade(request)
    assert first.calls == 1 and second.calls == 1
    assert combined.success is False
    assert combined.quality == pytest.approx(0.7)
    assert combined.regression is True
    assert combined.safety_violation is True
    assert combined.cost_usd == pytest.approx(0.05)
    assert combined.reason == "grader-1: first; grader-2: second"
    assert MultiGrader((first,)).graders == (first,)
    no_cost = MultiGrader(
        (
            _Dummy(GraderVerdict(success=True, quality=1.0)),
            _Dummy(GraderVerdict(success=True, quality=1.0)),
        )
    ).grade(request)
    assert no_cost.cost_usd is None
    assert no_cost.reason is None


def test_acp_harness_configuration_guards(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        AcpHarness(())
    with pytest.raises(ValueError):
        AcpHarness(("agent",), timeout_seconds=-1)
    harness = AcpHarness(("custom-agent", "--flag"))
    assert harness.harness_id == "custom-agent"
    assert harness.permission_policy is PermissionPolicy.DENY
    named = AcpHarness(
        ("custom-agent",),
        harness_id="my-harness",
        permission_policy="allow-session",  # type: ignore[arg-type]
    )
    assert named.harness_id == "my-harness"
    assert named.permission_policy is PermissionPolicy.ALLOW_SESSION
    no_grader = AcpHarness(("custom-agent",))
    with pytest.raises(ExecutionError, match="requires --grader-command"):
        no_grader.run(_request(tmp_path))
    with pytest.raises(HarnessError, match="was not found"):
        AcpHarness(
            (str(tmp_path / "missing-agent"),),
            grader=_grader(),
        ).run(_request(tmp_path))
    not_a_dir = tmp_path / "file.txt"
    not_a_dir.write_text("x", encoding="utf-8")
    with pytest.raises(HarnessError, match="could not start"):
        AcpHarness(
            _agent_command("normal"),
            grader=_grader(),
        ).run(_request(not_a_dir))


def test_acp_harness_normal_run_and_outcome_mapping(tmp_path: Path) -> None:
    harness = AcpHarness(
        _agent_command("normal"),
        harness_id="fake-acp",
        timeout_seconds=10,
        grader=_grader(),
    )
    outcome = harness.run(_request(tmp_path))
    assert outcome.success is True
    assert outcome.quality == 0.9
    assert outcome.cost_usd == 0.02
    assert outcome.latency_ms >= 0
    assert outcome.tool_calls == 2
    assert outcome.human_interventions == 0
    assert outcome.regression is False
    assert outcome.safety_violation is False
    assert outcome.error is None
    assert outcome.trace_ref == "acp/fake-acp/task-set-1/case-1"
    payload = outcome.trace_payload
    assert payload is not None
    assert payload["stop_reason"] == "end_turn"
    assert payload["final_text"] == "Hello world"
    assert payload["tool_calls"] == [
        {"name": "read_file", "status": "completed"},
        {"name": "search", "status": "completed"},
    ]
    assert payload["permission_denials"] == 0
    assert payload["usage"] == {"input_tokens": 10, "output_tokens": 4}
    assert payload["metadata"] == {"tag": "one"}

    with harness.variant_scope("variant-x"):
        scoped = harness.run(_request(tmp_path))
    assert scoped.trace_ref == "acp/fake-acp/variant-x/task-set-1/case-1"

    long_harness = AcpHarness(
        _agent_command("long-text"),
        harness_id="..",
        timeout_seconds=10,
        grader=_grader(),
    )
    long_outcome = long_harness.run(_request(tmp_path))
    assert long_outcome.trace_ref == "acp/_/task-set-1/case-1"
    assert long_outcome.trace_payload is not None
    final_text = str(long_outcome.trace_payload["final_text"])
    assert len(final_text.encode("utf-8")) == 16 * 1024


def test_acp_permission_policies_and_fs_requests(tmp_path: Path) -> None:
    deny = AcpHarness(
        _agent_command("permission"),
        harness_id="deny",
        timeout_seconds=10,
        grader=_grader(),
    )
    denied = deny.run(_request(tmp_path))
    assert denied.trace_payload is not None
    assert "reject-once" in str(denied.trace_payload["final_text"])
    assert denied.trace_payload["permission_denials"] == 1
    assert denied.trace_payload["permission_allowances"] == 0
    assert denied.human_interventions == 0

    allow = AcpHarness(
        _agent_command("permission"),
        harness_id="allow",
        timeout_seconds=10,
        grader=_grader(),
        permission_policy=PermissionPolicy.ALLOW_SESSION,
    )
    allowed = allow.run(_request(tmp_path))
    assert allowed.trace_payload is not None
    assert "allow-once" in str(allowed.trace_payload["final_text"])
    assert allowed.trace_payload["permission_denials"] == 0
    assert allowed.trace_payload["permission_allowances"] == 1

    two = AcpHarness(
        _agent_command("permission-two"),
        harness_id="two",
        timeout_seconds=10,
        grader=_grader(),
    )
    two_outcome = two.run(_request(tmp_path))
    assert two_outcome.trace_payload is not None
    assert two_outcome.trace_payload["permission_denials"] == 2
    allow_two = AcpHarness(
        _agent_command("permission-two"),
        timeout_seconds=10,
        grader=_grader(),
        permission_policy=PermissionPolicy.ALLOW_SESSION,
    )
    allow_two_outcome = allow_two.run(_request(tmp_path))
    assert allow_two_outcome.trace_payload is not None
    assert allow_two_outcome.trace_payload["permission_denials"] == 0
    assert allow_two_outcome.trace_payload["permission_allowances"] == 2

    cancelled = AcpHarness(
        _agent_command("permission-cancelled"),
        timeout_seconds=10,
        grader=_grader(),
    )
    cancelled_outcome = cancelled.run(_request(tmp_path))
    assert cancelled_outcome.trace_payload is not None
    assert "cancelled" in str(cancelled_outcome.trace_payload["final_text"])
    assert cancelled_outcome.trace_payload["permission_denials"] == 1
    assert cancelled_outcome.trace_payload["permission_allowances"] == 0

    allow_cancelled = AcpHarness(
        _agent_command("permission-cancelled"),
        timeout_seconds=10,
        grader=_grader(),
        permission_policy=PermissionPolicy.ALLOW_SESSION,
    )
    allow_cancelled_outcome = allow_cancelled.run(_request(tmp_path))
    assert allow_cancelled_outcome.trace_payload is not None
    assert "cancelled" in str(
        allow_cancelled_outcome.trace_payload["final_text"]
    )
    assert allow_cancelled_outcome.trace_payload["permission_denials"] == 0
    assert allow_cancelled_outcome.trace_payload["permission_allowances"] == 0

    fs_harness = AcpHarness(
        _agent_command("fs"),
        timeout_seconds=10,
        grader=_grader(),
    )
    fs_outcome = fs_harness.run(_request(tmp_path))
    assert fs_outcome.trace_payload is not None
    assert "-32601" in str(fs_outcome.trace_payload["final_text"])

    no_id = AcpHarness(
        _agent_command("permission-no-id"),
        timeout_seconds=10,
        grader=_grader(),
    )
    no_id_outcome = no_id.run(_request(tmp_path))
    assert no_id_outcome.trace_payload is not None
    assert "cancelled" in str(no_id_outcome.trace_payload["final_text"])
    assert no_id_outcome.trace_payload["permission_denials"] == 1

    name_fallback = AcpHarness(
        _agent_command("permission-name-fallback"),
        timeout_seconds=10,
        grader=_grader(),
    )
    fallback_outcome = name_fallback.run(_request(tmp_path))
    assert fallback_outcome.trace_payload is not None
    assert "r1" in str(fallback_outcome.trace_payload["final_text"])


def test_acp_update_variants_and_cost_fallback(tmp_path: Path) -> None:
    wrong_id = AcpHarness(
        _agent_command("wrong-id"),
        timeout_seconds=10,
        grader=_grader(),
    )
    wrong_outcome = wrong_id.run(_request(tmp_path))
    assert wrong_outcome.trace_payload is not None
    assert wrong_outcome.trace_payload["final_text"] == ""
    assert wrong_outcome.success is False

    usage_update = AcpHarness(
        _agent_command("usage-update"),
        timeout_seconds=10,
        grader=_grader(),
    )
    usage_outcome = usage_update.run(_request(tmp_path))
    assert usage_outcome.trace_payload is not None
    assert usage_outcome.trace_payload["usage"] == {"input_tokens": 3}

    direct = AcpHarness(
        _agent_command("direct-update"),
        timeout_seconds=10,
        grader=_grader(),
    )
    direct_outcome = direct.run(_request(tmp_path))
    assert direct_outcome.trace_payload is not None
    assert direct_outcome.trace_payload["final_text"] == "direct"

    bad_usage = AcpHarness(
        _agent_command("bad-usage"),
        timeout_seconds=10,
        grader=_grader(),
    )
    bad_usage_outcome = bad_usage.run(_request(tmp_path))
    assert bad_usage_outcome.trace_payload is not None
    assert bad_usage_outcome.trace_payload["final_text"] == "bad"

    no_cost_grader = Grader(
        (
            sys.executable,
            "-c",
            "import json, sys; json.load(sys.stdin); "
            "print(json.dumps({'success': True, 'quality': 0.5}))",
        )
    )
    cost_harnes = AcpHarness(
        _agent_command("usage-cost"),
        timeout_seconds=10,
        grader=no_cost_grader,
    )
    assert cost_harnes.run(_request(tmp_path)).cost_usd == 0.5
    zero_harnes = AcpHarness(
        _agent_command("normal"),
        timeout_seconds=10,
        grader=no_cost_grader,
    )
    assert zero_harnes.run(_request(tmp_path)).cost_usd == 0.0


@pytest.mark.parametrize(
    ("mode", "message"),
    [
        ("invalid-json", "invalid JSON"),
        ("list-message", "JSON object"),
        ("invalid-message", "invalid JSON-RPC message"),
        ("protocol-error", "session/prompt failed"),
        ("non-object-result", "non-object result"),
        ("no-stop-reason", "stopReason"),
        ("init-error", "initialize failed"),
        ("no-session-id", "sessionId"),
        ("huge-message", "exceeds"),
        ("exit", "exited before completing"),
    ],
)
def test_acp_protocol_failures_abort_replay(
    tmp_path: Path, mode: str, message: str
) -> None:
    harness = AcpHarness(
        _agent_command(mode),
        timeout_seconds=10,
        grader=_grader(),
    )
    with pytest.raises(HarnessError, match=message):
        harness.run(_request(tmp_path))


def test_acp_timeout_and_grader_failure(tmp_path: Path) -> None:
    harness = AcpHarness(
        _agent_command("sleep"),
        timeout_seconds=0.2,
        grader=_grader(),
    )
    with pytest.raises(HarnessError, match="timed out"):
        harness.run(_request(tmp_path))
    broken_grader = Grader(
        (sys.executable, "-c", "import sys; sys.exit(1)")
    )
    with pytest.raises(HarnessError, match="grader exited"):
        AcpHarness(
            _agent_command("normal"),
            timeout_seconds=10,
            grader=broken_grader,
        ).run(_request(tmp_path))


def test_acp_session_close_and_timeout_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    method_log = tmp_path / "methods.jsonl"
    monkeypatch.setenv("FAKE_ACP_METHOD_LOG", str(method_log))
    harness = AcpHarness(
        _agent_command("normal"),
        timeout_seconds=10,
        grader=_grader(),
    )
    harness.run(_request(tmp_path))
    methods = [
        json.loads(line)["method"]
        for line in method_log.read_text(encoding="utf-8").splitlines()
    ]
    assert methods.index("session/close") > methods.index("session/prompt")

    method_log.write_text("", encoding="utf-8")
    no_close = AcpHarness(
        _agent_command("no-close-capability"),
        timeout_seconds=10,
        grader=_grader(),
    )
    no_close.run(_request(tmp_path))
    no_close_methods = [
        json.loads(line)["method"]
        for line in method_log.read_text(encoding="utf-8").splitlines()
    ]
    assert "session/close" not in no_close_methods

    method_log.write_text("", encoding="utf-8")
    slow = AcpHarness(
        _agent_command("cancel-log"),
        timeout_seconds=0.2,
        grader=_grader(),
    )
    with pytest.raises(HarnessError, match="timed out"):
        slow.run(_request(tmp_path))
    entries = [
        json.loads(line)
        for line in method_log.read_text(encoding="utf-8").splitlines()
    ]
    cancel_messages = [
        entry for entry in entries if entry["method"] == "session/cancel"
    ]
    assert cancel_messages
    assert cancel_messages[-1]["params"] == {"sessionId": "session-1"}


def _write_skill(root: Path) -> Path:
    skill = root / "medical-literature"
    adapter = skill / "adapters" / "claude-next"
    adapter.mkdir(parents=True, exist_ok=True)
    (skill / "SKILL.md").write_text(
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
    return skill


def _write_task_set(root: Path) -> Path:
    task_set = root / "medical-qa-v3"
    task_set.mkdir(parents=True, exist_ok=True)
    (task_set / "evaluator.json").write_text(
        '{"evaluator_id": "grader-v1"}', encoding="utf-8"
    )
    (task_set / "cases.json").write_text(
        json.dumps(
            {
                "cases": [
                    {
                        "id": "c1",
                        "prompt": "Summarize the trial.",
                        "metadata": {"case_tag": "one"},
                    },
                    {"id": "c2", "prompt": "Grade the evidence."},
                ]
            }
        ),
        encoding="utf-8",
    )
    return task_set


def _write_models(root: Path) -> tuple[Path, Path]:
    old_model = root / "old-model.json"
    new_model = root / "new-model.json"
    old_model.write_text(
        json.dumps(
            {
                "model_id": "claude-prev",
                "provider": "test",
                "display_name": "Claude Prev",
                "context_window": 1000,
                "max_output_tokens": 100,
            }
        ),
        encoding="utf-8",
    )
    new_model.write_text(
        json.dumps(
            {
                "model_id": "claude-next",
                "provider": "test",
                "display_name": "Claude Next",
                "context_window": 2000,
                "max_output_tokens": 200,
                "adapter_key": "claude-next",
            }
        ),
        encoding="utf-8",
    )
    return old_model, new_model


def _write_workflow(root: Path) -> Path:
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
    return workflow


def _base_evaluate_args(tmp_path: Path) -> list[str]:
    skill = _write_skill(tmp_path)
    task_set = _write_task_set(tmp_path)
    old_model, new_model = _write_models(tmp_path)
    workflow = _write_workflow(tmp_path)
    legacy = tmp_path / "legacy.txt"
    legacy.write_text("LEGACY RULES.\n", encoding="utf-8")
    return [
        "evaluate",
        "--skill-dir",
        str(skill),
        "--task-set",
        str(task_set),
        "--old-model",
        str(old_model),
        "--new-model",
        str(new_model),
        "--version",
        "1.2.0",
        "--legacy-file",
        str(legacy),
        "--artifact-prefix",
        "traces/upgrade",
        "--workflow",
        str(workflow),
        "--workflow-version",
        "2.0.0",
    ]


def test_evaluate_acp_full_pipeline_with_records_and_traces(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _base_evaluate_args(tmp_path)
    records_dir = tmp_path / "records"
    trace_dir = tmp_path / "traces"
    output = tmp_path / "comparison.json"
    agent_command = f"{sys.executable} {_AGENT} --mode normal"
    grader_command = f"{sys.executable} {_GRADER}"
    assert (
        main(
            [
                *base,
                "--harness-protocol",
                "acp",
                "--harness-command",
                agent_command,
                "--harness-id",
                "fake-acp",
                "--grader-command",
                grader_command,
                "--grader-timeout",
                "10",
                "--acp-permission-policy",
                "allow-session",
                "--timeout",
                "30",
                "--output",
                str(output),
                "--records-dir",
                str(records_dir),
                "--run-id",
                "acp-run",
                "--trace-dir",
                str(trace_dir),
            ]
        )
        == 0
    )
    stdout = capsys.readouterr().out
    assert "records written:" in stdout
    assert "trace payloads written:" in stdout
    assert "(12)" in stdout
    meta = json.loads(
        (
            records_dir / "acp-run" / "evaluation.meta"
        ).read_text(encoding="utf-8")
    )
    assert meta == {
        "harness_id": "fake-acp",
        "skill_name": "medical-literature",
        "trace_dir": str(trace_dir.resolve()),
    }
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert set(payload["traces"]) == {
        "old-model+old-skill",
        "new-model+no-skill",
        "new-model+old-skill",
        "new-model+core-only",
        "new-model+core-adapter",
        "new-model+optimized-workflow",
    }
    assert all(len(refs) == 2 for refs in payload["traces"].values())
    records_path = records_dir / "acp-run" / "new-model+core-adapter.jsonl"
    rows = [
        json.loads(line)
        for line in records_path.read_text(encoding="utf-8").splitlines()
    ]
    assert [row["case_id"] for row in rows] == ["c1", "c2"]
    first = rows[0]
    assert first["quality"] == pytest.approx(0.9)
    assert first["success"] is True
    assert first["cost_usd"] == pytest.approx(0.02)
    assert first["tool_calls"] == 2
    assert first["human_interventions"] == 0
    assert first["regression"] is False
    assert first["safety_violation"] is False
    assert (
        first["trace_ref"]
        == "acp/fake-acp/new-model+core-adapter/medical-qa-v3/c1"
    )
    trace_file = (
        trace_dir
        / "acp"
        / "fake-acp"
        / "new-model+core-adapter"
        / "medical-qa-v3"
        / "c1.json"
    )
    trace_payload = json.loads(trace_file.read_text(encoding="utf-8"))
    assert trace_payload["stop_reason"] == "end_turn"
    assert trace_payload["final_text"] == "Hello world"
    assert trace_payload["metadata"] == {"case_tag": "one"}
    assert trace_payload["permission_denials"] == 0


def test_evaluate_protocol_argument_validation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    harness = f"{sys.executable} {_AGENT} --mode normal"
    grader = f"{sys.executable} {_GRADER}"
    base = _base_evaluate_args(tmp_path)
    assert (
        main([*base, "--harness-command", harness, "--grader-command", grader])
        == 1
    )
    assert "require --harness-protocol acp" in capsys.readouterr().err
    assert (
        main(
            [
                *base,
                "--harness-command",
                harness,
                "--acp-permission-policy",
                "deny",
            ]
        )
        == 1
    )
    assert "require --harness-protocol acp" in capsys.readouterr().err
    assert (
        main([*base, "--harness-command", harness, "--grader-timeout", "5"])
        == 1
    )
    assert "require --harness-protocol acp" in capsys.readouterr().err
    assert (
        main(
            [
                *base,
                "--harness-protocol",
                "acp",
                "--harness-command",
                harness,
            ]
        )
        == 1
    )
    assert "requires --grader-command" in capsys.readouterr().err
    assert (
        main(
            [
                *base,
                "--harness-protocol",
                "acp",
                "--harness-command",
                harness,
                "--grader-command",
                grader,
                "--grader-timeout",
                "0",
            ]
        )
        == 1
    )
    assert "must be positive" in capsys.readouterr().err
    assert (
        main(
            [
                *base,
                "--harness-protocol",
                "acp",
                "--harness-command",
                "'unterminated",
                "--grader-command",
                grader,
            ]
        )
        == 1
    )
    assert "invalid command" in capsys.readouterr().err
    assert (
        main(
            [
                *base,
                "--harness-protocol",
                "acp",
                "--harness-command",
                harness,
                "--grader-command",
                "",
            ]
        )
        == 1
    )
    assert "invalid command" in capsys.readouterr().err


def test_evaluate_acp_repeated_grader_commands_aggregate(
    tmp_path: Path,
) -> None:
    base = _base_evaluate_args(tmp_path)
    second_grader = tmp_path / "second_grader.py"
    second_grader.write_text(
        "import json, sys\n"
        "json.load(sys.stdin)\n"
        "print(json.dumps({\n"
        "  'success': True, 'quality': 0.5, 'cost_usd': 0.03,\n"
        "  'reason': 'second grader'\n"
        "}))\n",
        encoding="utf-8",
    )
    records_dir = tmp_path / "records"
    assert (
        main(
            [
                *base,
                "--harness-protocol",
                "acp",
                "--harness-command",
                f"{sys.executable} {_AGENT} --mode normal",
                "--harness-id",
                "fake-acp",
                "--grader-command",
                f"{sys.executable} {_GRADER}",
                "--grader-command",
                f"{sys.executable} {second_grader}",
                "--records-dir",
                str(records_dir),
                "--run-id",
                "multi-grader",
            ]
        )
        == 0
    )
    rows = [
        json.loads(line)
        for line in (
            records_dir / "multi-grader" / "new-model+core-adapter.jsonl"
        ).read_text(encoding="utf-8").splitlines()
    ]
    assert rows[0]["quality"] == pytest.approx(0.7)
    assert rows[0]["cost_usd"] == pytest.approx(0.05)
