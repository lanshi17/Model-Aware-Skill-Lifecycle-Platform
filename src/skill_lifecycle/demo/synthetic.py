"""Fixed-seed synthetic evaluate inputs with optional DQ anomalies."""

from __future__ import annotations

import argparse
import copy
import json
import random
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from skill_lifecycle.domain.evaluation import (
    EvaluationRun,
    RunConfig,
    UpgradeComparison,
)
from skill_lifecycle.execution.models import HarnessOutcome
from skill_lifecycle.execution.replay import aggregate

_MODELS = ("model-alpha", "model-beta", "model-gamma")
_DEFAULT_TASK_SETS = ("medical-qa-v3", "literature-search-v2")
_EVALUATOR_ID = "grader-v1"
_ASSET_VERSION = "1.2.0"
_WORKFLOW_VERSION = "2.0.0"

_PROFILES: dict[RunConfig, dict[str, float]] = {
    RunConfig.OLD_MODEL_OLD_SKILL: {
        "quality": 0.62,
        "success": 0.60,
        "cost": 0.020,
        "latency": 800.0,
        "tools": 6.0,
        "human": 0.20,
        "regression": 0.030,
        "safety": 0.005,
    },
    RunConfig.NEW_NO_SKILL: {
        "quality": 0.56,
        "success": 0.52,
        "cost": 0.022,
        "latency": 850.0,
        "tools": 5.0,
        "human": 0.25,
        "regression": 0.040,
        "safety": 0.005,
    },
    RunConfig.NEW_OLD_SKILL: {
        "quality": 0.66,
        "success": 0.64,
        "cost": 0.024,
        "latency": 900.0,
        "tools": 6.0,
        "human": 0.18,
        "regression": 0.025,
        "safety": 0.005,
    },
    RunConfig.NEW_CORE_ONLY: {
        "quality": 0.70,
        "success": 0.68,
        "cost": 0.023,
        "latency": 880.0,
        "tools": 6.0,
        "human": 0.15,
        "regression": 0.020,
        "safety": 0.004,
    },
    RunConfig.NEW_CORE_ADAPTER: {
        "quality": 0.77,
        "success": 0.75,
        "cost": 0.026,
        "latency": 950.0,
        "tools": 7.0,
        "human": 0.12,
        "regression": 0.015,
        "safety": 0.004,
    },
    RunConfig.NEW_OPTIMIZED_WORKFLOW: {
        "quality": 0.82,
        "success": 0.80,
        "cost": 0.034,
        "latency": 1_100.0,
        "tools": 9.0,
        "human": 0.10,
        "regression": 0.010,
        "safety": 0.020,
    },
}


@dataclass(frozen=True)
class GenerationResult:
    output_dir: Path
    seed: int
    models: tuple[str, ...]
    comparisons: int
    task_sets: tuple[str, ...]
    cases_per_task_set: int
    case_records: int
    summary_runs: int
    dirty_case_records: int
    dirty_summary_runs: int


def generate_dataset(
    output_dir: Path | str,
    *,
    seed: int = 20261214,
    task_sets: Sequence[str] = _DEFAULT_TASK_SETS,
    cases_per_task_set: int = 20,
    include_anomalies: bool = False,
    task_set_count: int | None = None,
    task_set_prefix: str = "task-set",
) -> GenerationResult:
    """Write 3 cyclic model upgrades x 6 configs x task sets x cases.

    The cyclic pairing lets all three models appear as a new model in one
    valid comparison and as the old model in another, while each comparison
    itself satisfies the old/new model constraint.
    """
    if cases_per_task_set <= 0:
        raise ValueError("cases_per_task_set must be positive")
    if task_set_count is not None:
        if task_set_count <= 0:
            raise ValueError("task_set_count must be positive")
        task_sets = tuple(
            f"{task_set_prefix}-{index:03d}"
            for index in range(task_set_count)
        )
    if not task_sets:
        raise ValueError("at least one task set is required")
    root = Path(output_dir)
    root.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)
    model_offsets = {
        model: (index - 1) * 0.015 for index, model in enumerate(_MODELS)
    }
    task_offsets = {
        task_set: (index - 0.5) * 0.03 for index, task_set in enumerate(task_sets)
    }
    comparisons = tuple(
        zip(_MODELS, _MODELS[1:] + _MODELS[:1], strict=True)
    )
    total_records = 0
    total_summary_runs = 0
    sample_records: dict[tuple[str, str, RunConfig], dict[str, Any]] = {}
    first_summary_path: Path | None = None
    first_summary_payload: dict[str, Any] | None = None
    second_summary_path: Path | None = None
    second_summary_payload: dict[str, Any] | None = None

    for old_model, new_model in comparisons:
        old_slug = old_model.removeprefix("model-")
        new_slug = new_model.removeprefix("model-")
        comparison_id = f"upgrade-{old_slug}-to-{new_slug}"
        for task_set in task_sets:
            run_id = f"demo-{comparison_id}-{task_set}"
            artifact_prefix = f"s3://demo-traces/{comparison_id}/{task_set}"
            runs: list[EvaluationRun] = []
            traces: dict[str, list[str]] = {}
            for config in RunConfig:
                records = _generate_config_records(
                    rng=rng,
                    config=config,
                    old_model=old_model,
                    new_model=new_model,
                    task_set=task_set,
                    model_offset=model_offsets[new_model],
                    task_offset=task_offsets[task_set],
                    cases_per_task_set=cases_per_task_set,
                    comparison_id=comparison_id,
                    run_id=run_id,
                    artifact_ref=f"{artifact_prefix}/{config.value}",
                )
                total_records += len(records)
                for record in records:
                    sample_records.setdefault(
                        (comparison_id, task_set, config), record
                    )

                relative_path = (
                    root
                    / "cases"
                    / comparison_id
                    / task_set
                    / f"{config.value}.jsonl"
                )
                _write_jsonl(relative_path, records)

                outcomes = [
                    HarnessOutcome(
                        success=record["success"],
                        quality=record["quality"],
                        cost_usd=record["cost_usd"],
                        latency_ms=record["latency_ms"],
                        tool_calls=record["tool_calls"],
                        human_interventions=record["human_interventions"],
                        regression=record["regression"],
                        safety_violation=record["safety_violation"],
                        trace_ref=record["trace_ref"],
                    )
                    for record in records
                ]
                metrics = aggregate(outcomes)
                asset_version = (
                    _ASSET_VERSION
                    if config
                    in {
                        RunConfig.OLD_MODEL_OLD_SKILL,
                        RunConfig.NEW_OLD_SKILL,
                        RunConfig.NEW_CORE_ONLY,
                        RunConfig.NEW_CORE_ADAPTER,
                    }
                    else None
                )
                workflow_version = (
                    _WORKFLOW_VERSION
                    if config is RunConfig.NEW_OPTIMIZED_WORKFLOW
                    else None
                )
                model_id = (
                    old_model
                    if config is RunConfig.OLD_MODEL_OLD_SKILL
                    else new_model
                )
                runs.append(
                    EvaluationRun(
                        config=config,
                        model_id=model_id,
                        asset_version=asset_version,
                        workflow_version=workflow_version,
                        task_set_id=task_set,
                        evaluator_id=_EVALUATOR_ID,
                        metrics=metrics,
                        artifact_ref=f"{artifact_prefix}/{config.value}",
                    )
                )
                traces[config.value] = [
                    str(record["trace_ref"])
                    for record in records
                    if record["trace_ref"] is not None
                ]

            comparison = UpgradeComparison(
                old_model_id=old_model,
                new_model_id=new_model,
                runs=tuple(runs),
            )
            payload = {
                "comparison": comparison.model_dump(mode="json"),
                "traces": traces,
            }
            summary_path = (
                root
                / "summaries"
                / f"{comparison_id}-{task_set}.json"
            )
            _write_json(summary_path, payload)
            total_summary_runs += len(runs)
            if first_summary_payload is None:
                first_summary_path = summary_path
                first_summary_payload = payload
            elif second_summary_payload is None:
                second_summary_path = summary_path
                second_summary_payload = payload

    dirty_cases = 0
    dirty_summaries = 0
    if include_anomalies:
        dirty_cases = _write_dirty_cases(root, sample_records)
        dirty_summaries = _write_dirty_summaries(
            root,
            first_summary_path=first_summary_path,
            first_summary_payload=first_summary_payload,
            second_summary_path=second_summary_path,
            second_summary_payload=second_summary_payload,
        )

    return GenerationResult(
        output_dir=root,
        seed=seed,
        models=_MODELS,
        comparisons=len(comparisons),
        task_sets=tuple(task_sets),
        cases_per_task_set=cases_per_task_set,
        case_records=total_records,
        summary_runs=total_summary_runs,
        dirty_case_records=dirty_cases,
        dirty_summary_runs=dirty_summaries,
    )


def _generate_config_records(
    *,
    rng: random.Random,
    config: RunConfig,
    old_model: str,
    new_model: str,
    task_set: str,
    model_offset: float,
    task_offset: float,
    cases_per_task_set: int,
    comparison_id: str,
    run_id: str,
    artifact_ref: str,
) -> list[dict[str, Any]]:
    profile = _PROFILES[config]
    is_old = config is RunConfig.OLD_MODEL_OLD_SKILL
    model = old_model if is_old else new_model
    quality_base = profile["quality"] + (0.0 if is_old else model_offset) + task_offset
    records: list[dict[str, Any]] = []
    for index in range(cases_per_task_set):
        quality = round(
            min(1.0, max(0.0, quality_base + rng.gauss(0.0, 0.04))), 6
        )
        success = rng.random() < profile["success"] + task_offset / 2
        cost = round(profile["cost"] * rng.uniform(0.85, 1.20), 6)
        latency = max(1, int(profile["latency"] * rng.uniform(0.80, 1.20)))
        tool_calls = max(
            0, int(round(profile["tools"] + rng.randint(-1, 2)))
        )
        human = 1 if rng.random() < profile["human"] else 0
        regression = rng.random() < profile["regression"]
        safety = rng.random() < profile["safety"]
        asset_version = (
            _ASSET_VERSION
            if config
            in {
                RunConfig.OLD_MODEL_OLD_SKILL,
                RunConfig.NEW_OLD_SKILL,
                RunConfig.NEW_CORE_ONLY,
                RunConfig.NEW_CORE_ADAPTER,
            }
            else None
        )
        workflow_version = (
            _WORKFLOW_VERSION
            if config is RunConfig.NEW_OPTIMIZED_WORKFLOW
            else None
        )
        records.append(
            {
                "task_set_id": task_set,
                "evaluator_id": _EVALUATOR_ID,
                "model_id": model,
                "config": config.value,
                "asset_version": asset_version,
                "workflow_version": workflow_version,
                "case_id": f"case-{index + 1:03d}",
                "success": success,
                "quality": quality,
                "cost_usd": cost,
                "latency_ms": latency,
                "tool_calls": tool_calls,
                "human_interventions": human,
                "regression": regression,
                "safety_violation": safety,
                "trace_ref": (
                    f"trace/{comparison_id}/{task_set}/{config.value}/"
                    f"case-{index + 1:03d}"
                ),
                "artifact_ref": artifact_ref,
                "run_id": run_id,
                "comparison_id": comparison_id,
                "old_model_id": old_model,
                "new_model_id": new_model,
            }
        )
    return records


def _write_dirty_cases(
    root: Path,
    sample_records: dict[tuple[str, str, RunConfig], dict[str, Any]],
) -> int:
    keys = sorted(sample_records)
    core_key = next(
        key for key in keys if key[2] is RunConfig.NEW_CORE_ADAPTER
    )
    old_key = next(
        key for key in keys if key[2] is RunConfig.OLD_MODEL_OLD_SKILL
    )
    base = sample_records[core_key]
    old = sample_records[old_key]
    rows: list[str] = ["{this is not json"]

    def add(record: dict[str, Any]) -> None:
        rows.append(json.dumps(record, sort_keys=True))

    missing = copy.deepcopy(base)
    del missing["case_id"]
    add(missing)

    bad_quality = copy.deepcopy(base)
    bad_quality["quality"] = 1.5
    add(bad_quality)

    bad_success = copy.deepcopy(base)
    bad_success["success"] = 2
    add(bad_success)

    negative_cost = copy.deepcopy(base)
    negative_cost["cost_usd"] = -0.5
    add(negative_cost)

    negative_latency = copy.deepcopy(base)
    negative_latency["latency_ms"] = -10
    add(negative_latency)

    mixed_task_set = copy.deepcopy(base)
    mixed_task_set["task_set_id"] = "other-task-set"
    add(mixed_task_set)

    mixed_evaluator = copy.deepcopy(base)
    mixed_evaluator["evaluator_id"] = "other-evaluator"
    add(mixed_evaluator)

    mismatch = copy.deepcopy(old)
    mismatch["config"] = RunConfig.NEW_NO_SKILL.value
    mismatch["asset_version"] = None
    mismatch["workflow_version"] = None
    add(mismatch)

    conflict = copy.deepcopy(base)
    conflict["quality"] = min(1.0, base["quality"] + 0.01)
    conflict["trace_ref"] = str(base["trace_ref"]) + "/conflict"
    add(conflict)

    duplicate_key = copy.deepcopy(base)
    duplicate_key["quality"] = max(0.0, base["quality"] - 0.01)
    add(duplicate_key)

    duplicate_case = copy.deepcopy(base)
    duplicate_case["asset_version"] = "9.9.9"
    add(duplicate_case)

    incomplete = copy.deepcopy(base)
    del incomplete["asset_version"]
    add(incomplete)

    path = root / "dirty" / "dirty-cases.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return len(rows)


def _write_dirty_summaries(
    root: Path,
    *,
    first_summary_path: Path | None,
    first_summary_payload: dict[str, Any] | None,
    second_summary_path: Path | None,
    second_summary_payload: dict[str, Any] | None,
) -> int:
    written = 0
    if first_summary_path is not None and first_summary_payload is not None:
        tampered = copy.deepcopy(first_summary_payload)
        runs = tampered["comparison"]["runs"]
        target = next(
            run
            for run in runs
            if run["config"] == RunConfig.NEW_CORE_ADAPTER.value
        )
        target["metrics"]["quality"] = 0.99
        _write_json(first_summary_path, tampered)

        latency = copy.deepcopy(tampered)
        latency_run = latency["comparison"]["runs"][0]
        latency_run["metrics"]["latency_p50_ms"] = 9_999
        latency_run["metrics"]["latency_p95_ms"] = 1
        _write_json(root / "summaries" / "zz-bad-latency-summary.json", latency)
        written += 1

    if second_summary_path is not None and second_summary_payload is not None:
        incomplete = copy.deepcopy(second_summary_payload)
        runs = incomplete["comparison"]["runs"]
        incomplete["comparison"]["runs"] = [
            run
            for run in runs
            if run["config"] != RunConfig.NEW_CORE_ONLY.value
        ]
        _write_json(second_summary_path, incomplete)
        written += 1
    return written


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(
            json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
            for record in records
        ),
        encoding="utf-8",
    )


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate deterministic synthetic evaluate inputs."
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=20261214)
    parser.add_argument("--cases", type=int, default=20)
    parser.add_argument(
        "--task-set",
        action="append",
        dest="task_sets",
        help="task set id; repeat to override the two defaults",
    )
    parser.add_argument(
        "--task-set-count",
        type=int,
        help="generate this many sequential task sets instead of --task-set",
    )
    parser.add_argument("--task-set-prefix", default="task-set")
    parser.add_argument(
        "--demo-anomalies",
        action="store_true",
        help="inject quarantine, conflict, tampered-summary, and missing-config examples",
    )
    args = parser.parse_args(argv)
    result = generate_dataset(
        args.output,
        seed=args.seed,
        task_sets=tuple(args.task_sets or _DEFAULT_TASK_SETS),
        cases_per_task_set=args.cases,
        include_anomalies=args.demo_anomalies,
        task_set_count=args.task_set_count,
        task_set_prefix=args.task_set_prefix,
    )
    print(f"generated: {result.output_dir}")
    print(
        f"models={len(result.models)} comparisons={result.comparisons} "
        f"task_sets={len(result.task_sets)} "
        f"cases_per_task_set={result.cases_per_task_set} "
        f"case_records={result.case_records} summary_runs={result.summary_runs}"
    )
    if result.dirty_case_records:
        print(
            f"demo anomalies: dirty_case_lines={result.dirty_case_records} "
            f"dirty_summary_files={result.dirty_summary_runs}"
        )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
