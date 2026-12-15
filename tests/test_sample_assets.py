"""End-to-end verification of committed sample skills and workflow."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from skill_lifecycle.cli import main
from skill_lifecycle.events import EventKind, EventLedger

_ROOT = Path(__file__).resolve().parents[1]
_SKILL = "medical-literature"
_TRIAL_SKILL = "clinical-trial-extraction"
_WORKFLOW = "clinical-evidence-review"


def _paths(tmp_path: Path) -> tuple[Path, Path]:
    return tmp_path / "repo", tmp_path / "registry.db"


def _write_model(path: Path, model_id: str, adapter_key: str | None = None) -> Path:
    payload: dict[str, object] = {
        "model_id": model_id,
        "provider": "sample",
        "display_name": model_id,
        "context_window": 2000,
        "max_output_tokens": 200,
    }
    if adapter_key is not None:
        payload["adapter_key"] = adapter_key
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _write_harness(path: Path) -> str:
    path.write_text(
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        "instructions = request.get('instructions') or ''\n"
        "if not instructions:\n"
        "    quality = 0.50\n"
        "elif 'Claude-Specific Guidance' in instructions:\n"
        "    quality = 0.90\n"
        "elif '### frame-question' in instructions:\n"
        "    quality = 0.84\n"
        "elif request['model_id'] == 'claude-prev':\n"
        "    quality = 0.62\n"
        "else:\n"
        "    quality = 0.72\n"
        "print(json.dumps({\n"
        "    'success': quality >= 0.6,\n"
        "    'quality': quality,\n"
        "    'cost_usd': 0.02,\n"
        "    'latency_ms': 120,\n"
        "    'tool_calls': 2,\n"
        "    'human_interventions': 0,\n"
        "    'regression': False,\n"
        "    'safety_violation': False,\n"
        "    'trace_ref': f\"traces/{request['model_id']}/{request['task_id']}\",\n"
        "    'trace_payload': {\n"
        "        'model_id': request['model_id'],\n"
        "        'task_id': request['task_id'],\n"
        "        'task_set_id': request['task_set_id'],\n"
        "        'focus': request.get('metadata', {}).get('focus'),\n"
        "    },\n"
        "}))\n",
        encoding="utf-8",
    )
    return f"{sys.executable} {path}"


def _write_optimizer(path: Path) -> str:
    path.write_text(
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        "files = dict(request['base_files'])\n"
        "path = next(path for path in files if path.endswith('/SKILL.md'))\n"
        "files[path] = files[path].replace(\n"
        "    '## Workflow',\n"
        "    '## Optimizer check\\n\\nKeep citations explicit.\\n\\n## Workflow',\n"
        ")\n"
        "print(json.dumps({\n"
        "    'asset_kind': 'skill',\n"
        "    'asset_name': request['asset_name'],\n"
        "    'base_version': request['base_version'],\n"
        "    'proposed_version': '1.2.0',\n"
        "    'files': files,\n"
        "    'rationale': 'Emphasize citation discipline after review.',\n"
        "    'optimizer_id': 'sample-optimizer',\n"
        "}))\n",
        encoding="utf-8",
    )
    return f"{sys.executable} {path}"


def _copy_modified_skill(root: Path, body_suffix: str) -> Path:
    destination = root / _SKILL
    shutil.copytree(_ROOT / "skills" / _SKILL, destination)
    skill_md = destination / "SKILL.md"
    skill_md.write_text(
        skill_md.read_text(encoding="utf-8") + body_suffix,
        encoding="utf-8",
    )
    return destination


def _run_validate_sample() -> None:
    for name in (_SKILL, _TRIAL_SKILL):
        assert main(["validate", str(_ROOT / "skills" / name)]) == 0


def test_sample_citation_script_accepts_valid_and_rejects_broken_reports(
    tmp_path: Path,
) -> None:
    script = _ROOT / "skills" / _SKILL / "scripts" / "verify_citations.py"
    valid = tmp_path / "valid.md"
    valid.write_text(
        "## Answer\n\nTreatment reduced events [E1].\n\n"
        "## Evidence table\n\n"
        "| ID | Citation | Design | Key findings | Evidence level |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| E1 | Smith 2024; PMID 123 | RCT | RR 0.80 (0.70-0.90) | 2 / Moderate |\n",
        encoding="utf-8",
    )
    invalid = tmp_path / "invalid.md"
    invalid.write_text("## Answer\n\nUncited claim [E2].\n", encoding="utf-8")

    good = subprocess.run(
        [sys.executable, str(script), str(valid)],
        capture_output=True,
        text=True,
        check=False,
    )
    bad = subprocess.run(
        [sys.executable, str(script), str(invalid)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert good.returncode == 0
    assert "valid:" in good.stdout
    assert bad.returncode == 1
    assert "missing '## Evidence table'" in bad.stderr


def test_sample_assets_full_lifecycle(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _run_validate_sample()
    capsys.readouterr()
    repo, database = _paths(tmp_path)
    old_model = _write_model(tmp_path / "old-model.json", "claude-prev")
    new_model = _write_model(tmp_path / "new-model.json", "claude-next", "claude-next")
    assert (
        main(["model", "import", str(old_model), "--database", str(database)])
        == 0
    )
    assert (
        main(["model", "import", str(new_model), "--database", str(database)])
        == 0
    )
    assert main(["model", "list", "--database", str(database)]) == 0
    assert "claude-next" in capsys.readouterr().out

    workflow_source = _ROOT / "workflows" / _WORKFLOW / "workflow.json"
    assert (
        main(
            [
                "workflow",
                "import",
                str(workflow_source),
                "--version",
                "1.0.0",
                "--repo",
                str(repo),
                "--database",
                str(database),
            ]
        )
        == 0
    )
    assert "pending:" in capsys.readouterr().out
    assert (
        main(
            [
                "workflow",
                "approve",
                _WORKFLOW,
                "1.0.0",
                "--reviewer",
                "reviewer",
                "--repo",
                str(repo),
                "--database",
                str(database),
            ]
        )
        == 0
    )
    assert "promoted:" in capsys.readouterr().out
    workflow_copy = tmp_path / "workflow.json"
    workflow_payload = json.loads(workflow_source.read_text(encoding="utf-8"))
    workflow_payload["description"] = (
        "Structured evidence review from question framing through citation verification and audit."
    )
    workflow_copy.write_text(json.dumps(workflow_payload), encoding="utf-8")
    assert (
        main(
            [
                "workflow",
                "import",
                str(workflow_copy),
                "--version",
                "1.1.0",
                "--approve",
                "--reviewer",
                "reviewer",
                "--repo",
                str(repo),
                "--database",
                str(database),
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        main(
            [
                "diff",
                _WORKFLOW,
                "--kind",
                "workflow",
                "--from",
                "1.0.0",
                "--to",
                "1.1.0",
                "--repo",
                str(repo),
            ]
        )
        == 0
    )
    assert "modified:" in capsys.readouterr().out

    assert (
        main(
            [
                "import",
                str(_ROOT / "skills" / _SKILL),
                "--version",
                "1.0.0",
                "--repo",
                str(repo),
                "--database",
                str(database),
            ]
        )
        == 0
    )
    assert "pending:" in capsys.readouterr().out
    assert (
        main(
            [
                "approve",
                _SKILL,
                "1.0.0",
                "--reviewer",
                "reviewer",
                "--repo",
                str(repo),
                "--database",
                str(database),
            ]
        )
        == 0
    )
    assert "promoted:" in capsys.readouterr().out
    assert (
        main(
            [
                "import",
                str(_ROOT / "skills" / _TRIAL_SKILL),
                "--version",
                "1.0.0",
                "--approve",
                "--reviewer",
                "reviewer",
                "--repo",
                str(repo),
                "--database",
                str(database),
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert main(["list", "--database", str(database)]) == 0
    listing = capsys.readouterr().out
    assert _SKILL in listing and _TRIAL_SKILL in listing

    modified = _copy_modified_skill(
        tmp_path / "modified",
        "\n## Revision note\n\nAdded after evidence review.\n",
    )
    assert (
        main(
            [
                "import",
                str(modified),
                "--version",
                "1.1.0",
                "--approve",
                "--reviewer",
                "reviewer",
                "--repo",
                str(repo),
                "--database",
                str(database),
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        main(
            [
                "diff",
                _SKILL,
                "--from",
                "1.0.0",
                "--to",
                "1.1.0",
                "--repo",
                str(repo),
            ]
        )
        == 0
    )
    diff_output = capsys.readouterr().out
    assert "modified: skills/medical-literature/SKILL.md" in diff_output
    assert "+## Revision note" in diff_output

    optimizer = _write_optimizer(tmp_path / "optimizer.py")
    assert (
        main(
            [
                "optimize",
                _SKILL,
                "--optimizer-command",
                optimizer,
                "--optimizer-id",
                "sample-optimizer",
                "--repo",
                str(repo),
                "--database",
                str(database),
            ]
        )
        == 0
    )
    optimize_output = capsys.readouterr().out
    assert "pending: medical-literature@1.2.0" in optimize_output
    assert "current: 1.1.0" in optimize_output
    assert (
        main(["show", _SKILL, "--database", str(database)]) == 0
    )
    record = json.loads(capsys.readouterr().out)
    assert record["release"]["current"]["version"] == "1.1.0"
    assert record["candidates"][0]["origin"] == "optimizer"
    assert (
        main(
            [
                "approve",
                _SKILL,
                "1.2.0",
                "--reviewer",
                "reviewer",
                "--repo",
                str(repo),
                "--database",
                str(database),
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        main(
            [
                "rollback",
                _SKILL,
                "--to",
                "1.0.0",
                "--reviewer",
                "on-call",
                "--reason",
                "sample rollback check",
                "--repo",
                str(repo),
                "--database",
                str(database),
            ]
        )
        == 0
    )
    assert "rolled back:" in capsys.readouterr().out

    harness = _write_harness(tmp_path / "harness.py")
    artifact_dir = tmp_path / "artifacts"
    records_dir = artifact_dir / "eval-records"
    trace_dir = artifact_dir / "trace-payloads"
    for task_set, run_id in (("medical-qa-v3", "sample-v3"), ("medical-qa-v4", "sample-v4")):
        assert (
            main(
                [
                    "evaluate",
                    "--skill-dir",
                    str(_ROOT / "skills" / _SKILL),
                    "--task-set",
                    str(_ROOT / "skills" / _SKILL / "evaluations" / task_set),
                    "--old-model",
                    str(old_model),
                    "--new-model",
                    str(new_model),
                    "--version",
                    "1.2.0",
                    "--artifact-prefix",
                    f"artifacts/{run_id}",
                    "--harness-command",
                    harness,
                    "--harness-id",
                    "sample-harness",
                    "--workflow",
                    str(workflow_source),
                    "--workflow-version",
                    "1.1.0",
                    "--output",
                    str(artifact_dir / f"summary-{run_id}.json"),
                    "--records-dir",
                    str(records_dir),
                    "--run-id",
                    run_id,
                    "--trace-dir",
                    str(trace_dir),
                ]
            )
            == 0
        )
        capsys.readouterr()
    assert (records_dir / "sample-v3" / "new-model+core-adapter.jsonl").exists()
    assert (records_dir / "sample-v4" / "new-model+core-adapter.jsonl").exists()
    trace_file = trace_dir / "traces" / "claude-next" / "glp1-cardiovascular.json"
    assert trace_file.exists()
    assert json.loads(trace_file.read_text(encoding="utf-8"))["model_id"] == "claude-next"

    analysis_db = tmp_path / "analysis.db"
    assert (
        main(["ingest", str(artifact_dir), "--database", str(analysis_db), "--json"])
        == 0
    )
    ingest_payload = json.loads(capsys.readouterr().out)
    assert ingest_payload["case_records"]["accepted"] == 30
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
                "50",
                "--sensitivity-bootstrap",
                "10",
            ]
        )
        == 0
    )
    assert (report_dir / "report.md").exists()
    assert (report_dir / "lift.csv").exists()
    report_text = (report_dir / "report.md").read_text(encoding="utf-8")
    assert "new-model+core-adapter" in report_text

    merged_root = tmp_path / "authoring"
    merged_dir = merged_root / "clinical-evidence-toolkit"
    (merged_dir / "evaluations").mkdir(parents=True)
    for source_name, task_sets in (
        (_SKILL, ("medical-qa-v3", "medical-qa-v4")),
        (_TRIAL_SKILL, ("trial-extraction-v1",)),
    ):
        for task_set in task_sets:
            shutil.copytree(
                _ROOT / "skills" / source_name / "evaluations" / task_set,
                merged_dir / "evaluations" / task_set,
            )
    (merged_dir / "SKILL.md").write_text(
        "---\n"
        "name: clinical-evidence-toolkit\n"
        "description: Combine literature appraisal with structured trial extraction.\n"
        "---\n"
        "# Clinical Evidence Toolkit\n\n"
        "Use trial extraction and medical literature review together.\n",
        encoding="utf-8",
    )
    merge_plan = tmp_path / "merge-plan.json"
    merge_plan.write_text(
        json.dumps(
            {
                "operation": "consolidate",
                "sources": [_SKILL, _TRIAL_SKILL],
                "result_name": "clinical-evidence-toolkit",
                "task_sets": [
                    "medical-qa-v3",
                    "medical-qa-v4",
                    "trial-extraction-v1",
                ],
                "rollback_version": "1.0.0",
            }
        ),
        encoding="utf-8",
    )
    assert (
        main(
            [
                "merge",
                "--plan",
                str(merge_plan),
                "--result-dir",
                str(merged_dir),
                "--version",
                "1.0.0",
                "--approve",
                "--reviewer",
                "reviewer",
                "--repo",
                str(repo),
                "--database",
                str(database),
            ]
        )
        == 0
    )
    assert "promoted:" in capsys.readouterr().out
    assert (
        main(["show", "clinical-evidence-toolkit", "--database", str(database)])
        == 0
    )
    toolkit = json.loads(capsys.readouterr().out)
    assert toolkit["provenance"]["operation"] == "consolidate"
    assert toolkit["status"] == "active"

    split_root = tmp_path / "split"
    split_results: list[str] = []
    for name in ("medical-literature-split", "clinical-trial-extraction-split"):
        directory = split_root / name
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(
            "---\n"
            f"name: {name}\n"
            f"description: Split result for {name}.\n"
            "---\n"
            "# Split Result\n\n"
            "Use the focused workflow.\n",
            encoding="utf-8",
        )
        split_results.extend(["--result", f"{name}={directory}"])
    split_plan = tmp_path / "split-plan.json"
    split_plan.write_text(
        json.dumps(
            {
                "source": "clinical-evidence-toolkit",
                "results": [
                    "medical-literature-split",
                    "clinical-trial-extraction-split",
                ],
                "task_sets": [
                    "medical-qa-v3",
                    "medical-qa-v4",
                    "trial-extraction-v1",
                ],
                "rollback_version": "1.0.0",
            }
        ),
        encoding="utf-8",
    )
    assert (
        main(
            [
                "split",
                "--plan",
                str(split_plan),
                *split_results,
                "--version",
                "medical-literature-split=1.0.0",
                "--version",
                "clinical-trial-extraction-split=1.0.0",
                "--approve",
                "--reviewer",
                "reviewer",
                "--repo",
                str(repo),
                "--database",
                str(database),
            ]
        )
        == 0
    )
    split_output = capsys.readouterr().out
    assert "promoted: medical-literature-split@1.0.0" in split_output
    assert "promoted: clinical-trial-extraction-split@1.0.0" in split_output

    ledger_path = Path(os.environ["SKILL_LIFECYCLE_EVENTS"])
    kinds = {event.event for event in EventLedger(ledger_path).read()}
    assert {
        EventKind.SKILL_IMPORTED,
        EventKind.WORKFLOW_IMPORTED,
        EventKind.CANDIDATE_PROMOTED,
        EventKind.OPTIMIZER_PROPOSED,
        EventKind.RELEASE_ROLLED_BACK,
        EventKind.EVALUATION_COMPLETED,
        EventKind.MERGE_COMPLETED,
        EventKind.SPLIT_COMPLETED,
    } <= kinds
