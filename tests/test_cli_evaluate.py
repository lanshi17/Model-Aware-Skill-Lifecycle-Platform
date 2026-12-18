"""CLI evaluate: six configurations driving a subprocess harness."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from skill_registry.analytics.ingest import ingest_directory
from skill_registry.analytics.store import AnalysisStore
from skill_registry.cli import main

_NAME = "medical-literature"


def _write_skill(
    root: Path, *, body: str = "# Instructions\n\nCore rules.\n"
) -> Path:
    skill_dir = root / _NAME
    adapter_dir = skill_dir / "adapters" / "claude-next"
    adapter_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        f"name: {_NAME}\n"
        "description: Search and grade medical literature.\n"
        "---\n"
        f"{body}",
        encoding="utf-8",
    )
    (adapter_dir / "SKILL.md").write_text(
        "---\n"
        "name: claude-next\n"
        "description: Adapter guidance.\n"
        "---\n"
        "Adapter rules.\n",
        encoding="utf-8",
    )
    return skill_dir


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
                    {"id": "c1", "prompt": "Summarize the trial."},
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


def _write_harness(root: Path) -> str:
    script = root / "harness.py"
    script.write_text(
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        "instructions = request.get('instructions') or ''\n"
        "if not instructions:\n"
        "    quality = 0.50\n"
        "elif 'LEGACY RULES' in instructions:\n"
        "    quality = 0.60\n"
        "elif 'Adapter rules.' in instructions:\n"
        "    quality = 0.90\n"
        "elif 'Core rules.' in instructions:\n"
        "    quality = 0.70\n"
        "elif 'Grade evidence.' in instructions:\n"
        "    quality = 0.80\n"
        "else:\n"
        "    quality = 0.55\n"
        "print(json.dumps({\n"
        "    'success': quality >= 0.6,\n"
        "    'quality': quality,\n"
        "    'cost_usd': 0.01,\n"
        "    'latency_ms': 10,\n"
        "    'tool_calls': 2,\n"
        "    'human_interventions': 0,\n"
        "    'trace_ref': 'trace/' + request['model_id'] + '/' + request['task_id'],\n"
        "    'trace_payload': {'model': request['model_id'], 'task': request['task_id']},\n"
        "}))\n",
        encoding="utf-8",
    )
    return f"{sys.executable} {script}"


def test_evaluate_runs_six_configurations(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    skill_dir = _write_skill(tmp_path)
    task_set = _write_task_set(tmp_path)
    old_model, new_model = _write_models(tmp_path)
    workflow = _write_workflow(tmp_path)
    harness = _write_harness(tmp_path)
    legacy = tmp_path / "legacy.txt"
    legacy.write_text("LEGACY RULES.\n", encoding="utf-8")
    output = tmp_path / "comparison.json"
    trace_dir = tmp_path / "trace-payloads"

    assert (
        main(
            [
                "evaluate",
                "--skill-dir",
                str(skill_dir),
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
                "--harness-command",
                harness,
                "--harness-id",
                "fake",
                "--timeout",
                "60",
                "--workflow",
                str(workflow),
                "--workflow-version",
                "2.0.0",
                "--output",
                str(output),
                "--trace-dir",
                str(trace_dir),
            ]
        )
        == 0
    )

    stdout = capsys.readouterr().out
    for config in (
        "old-model+old-skill",
        "new-model+no-skill",
        "new-model+old-skill",
        "new-model+core-only",
        "new-model+core-adapter",
        "new-model+optimized-workflow",
    ):
        assert config in stdout
    assert "+0.100" in stdout
    assert "+0.200" in stdout
    assert "+0.400" in stdout
    assert "+0.300" in stdout
    assert "written:" in stdout
    assert "records written:" not in stdout
    assert "trace payloads written:" in stdout
    assert "(12)" in stdout
    assert json.loads(
        (trace_dir / "trace" / "claude-next" / "c1.json").read_text(encoding="utf-8")
    ) == {"model": "claude-next", "task": "c1"}

    payload = json.loads(output.read_text(encoding="utf-8"))
    assert set(payload) == {"comparison", "traces"}
    runs = payload["comparison"]["runs"]
    assert len(runs) == 6
    assert payload["comparison"]["old_model_id"] == "claude-prev"
    assert payload["comparison"]["new_model_id"] == "claude-next"
    assert set(payload["traces"]) == {
        "old-model+old-skill",
        "new-model+no-skill",
        "new-model+old-skill",
        "new-model+core-only",
        "new-model+core-adapter",
        "new-model+optimized-workflow",
    }
    assert all(len(refs) == 2 for refs in payload["traces"].values())
    baseline = next(run for run in runs if run["config"] == "new-model+no-skill")
    assert baseline["asset_version"] is None
    adapter = next(
        run for run in runs if run["config"] == "new-model+core-adapter"
    )
    assert adapter["metrics"]["quality"] == pytest.approx(0.9)
    assert adapter["artifact_ref"] == "traces/upgrade/new-model+core-adapter"


def test_evaluate_records_dir_writes_complete_jsonl_per_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    skill_dir = _write_skill(tmp_path)
    task_set = _write_task_set(tmp_path)
    old_model, new_model = _write_models(tmp_path)
    workflow = _write_workflow(tmp_path)
    harness = _write_harness(tmp_path)
    legacy = tmp_path / "legacy.txt"
    legacy.write_text("LEGACY RULES.\n", encoding="utf-8")
    records_dir = tmp_path / "case-records"

    assert (
        main(
            [
                "evaluate",
                "--skill-dir",
                str(skill_dir),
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
                "--harness-command",
                harness,
                "--workflow",
                str(workflow),
                "--workflow-version",
                "2.0.0",
                "--output",
                str(tmp_path / "comparison.json"),
                "--records-dir",
                str(records_dir),
                "--run-id",
                "run-42",
            ]
        )
        == 0
    )
    assert "records written:" in capsys.readouterr().out
    meta_path = records_dir / "run-42" / "evaluation.meta"
    assert meta_path.is_file()
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["skill_name"] == "medical-literature"
    assert meta["harness_id"]

    required = {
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
    }
    configs = (
        "old-model+old-skill",
        "new-model+no-skill",
        "new-model+old-skill",
        "new-model+core-only",
        "new-model+core-adapter",
        "new-model+optimized-workflow",
    )
    for config in configs:
        path = records_dir / "run-42" / f"{config}.jsonl"
        assert path.exists()
        rows = [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
        ]
        assert len(rows) == 2
        assert [row["case_id"] for row in rows] == ["c1", "c2"]
        for row in rows:
            assert required <= set(row)
            assert row["task_set_id"] == "medical-qa-v3"
            assert row["evaluator_id"] == "grader-v1"
            assert row["config"] == config
            assert row["run_id"] == "run-42"
            assert row["old_model_id"] == "claude-prev"
            assert row["new_model_id"] == "claude-next"
            assert row["trace_ref"].startswith("trace/")

    no_skill_path = records_dir / "run-42" / "new-model+no-skill.jsonl"
    no_skill = json.loads(no_skill_path.read_text(encoding="utf-8").splitlines()[0])
    assert no_skill["asset_version"] is None
    assert no_skill["workflow_version"] is None

    database = tmp_path / "evaluate.db"
    with AnalysisStore(database) as store:
        ingested = ingest_directory(tmp_path, store)
    assert ingested.case_records.total == 12
    assert ingested.case_records.accepted == 12
    assert ingested.case_records.quarantined == 0
    assert ingested.summary_runs.total == 6
    assert ingested.summary_runs.accepted == 6
    assert ingested.group_issues == 0


def test_evaluate_reports_missing_task_set(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    skill_dir = _write_skill(tmp_path)
    old_model, new_model = _write_models(tmp_path)
    workflow = _write_workflow(tmp_path)
    harness = _write_harness(tmp_path)

    assert (
        main(
            [
                "evaluate",
                "--skill-dir",
                str(skill_dir),
                "--task-set",
                str(tmp_path / "missing"),
                "--old-model",
                str(old_model),
                "--new-model",
                str(new_model),
                "--version",
                "1.2.0",
                "--artifact-prefix",
                "traces/upgrade",
                "--harness-command",
                harness,
                "--workflow",
                str(workflow),
                "--workflow-version",
                "2.0.0",
            ]
        )
        == 1
    )
    assert "does not exist" in capsys.readouterr().err
