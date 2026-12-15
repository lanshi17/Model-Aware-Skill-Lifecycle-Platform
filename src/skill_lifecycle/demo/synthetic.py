"""Fixed-seed synthetic evaluate inputs with optional DQ anomalies."""

from __future__ import annotations

import argparse
import copy
import json
import random
from collections.abc import Sequence
from dataclasses import dataclass, field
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


@dataclass(frozen=True)
class _TaskSetArtifacts:
    case_records: int
    summary_runs: int
    summary_path: Path
    summary_payload: dict[str, Any]
    sample_records: dict[tuple[str, str, RunConfig], dict[str, Any]]


def _resolve_task_sets(
    task_sets: Sequence[str],
    *,
    task_set_count: int | None,
    task_set_prefix: str,
) -> tuple[str, ...]:
    resolved = tuple(task_sets)
    if task_set_count is not None:
        if task_set_count <= 0:
            raise ValueError("task_set_count must be positive")
        resolved = tuple(
            f"{task_set_prefix}-{index:03d}"
            for index in range(task_set_count)
        )
    if not resolved:
        raise ValueError("at least one task set is required")
    return resolved


def _asset_version_for(config: RunConfig) -> str | None:
    if config in {
        RunConfig.OLD_MODEL_OLD_SKILL,
        RunConfig.NEW_OLD_SKILL,
        RunConfig.NEW_CORE_ONLY,
        RunConfig.NEW_CORE_ADAPTER,
    }:
        return _ASSET_VERSION
    return None


def _workflow_version_for(config: RunConfig) -> str | None:
    if config is RunConfig.NEW_OPTIMIZED_WORKFLOW:
        return _WORKFLOW_VERSION
    return None


def _model_for_config(config: RunConfig, old_model: str, new_model: str) -> str:
    if config is RunConfig.OLD_MODEL_OLD_SKILL:
        return old_model
    return new_model


def _summary_run(
    records: list[dict[str, Any]],
    *,
    config: RunConfig,
    old_model: str,
    new_model: str,
    task_set: str,
    artifact_ref: str,
) -> EvaluationRun:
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
    return EvaluationRun(
        config=config,
        model_id=_model_for_config(config, old_model, new_model),
        asset_version=_asset_version_for(config),
        workflow_version=_workflow_version_for(config),
        task_set_id=task_set,
        evaluator_id=_EVALUATOR_ID,
        metrics=aggregate(outcomes),
        artifact_ref=artifact_ref,
    )


def _generate_task_set_artifacts(
    *,
    root: Path,
    rng: random.Random,
    old_model: str,
    new_model: str,
    comparison_id: str,
    task_set: str,
    model_offset: float,
    task_offset: float,
    cases_per_task_set: int,
) -> _TaskSetArtifacts:
    run_id = f"demo-{comparison_id}-{task_set}"
    artifact_prefix = f"s3://demo-traces/{comparison_id}/{task_set}"
    runs: list[EvaluationRun] = []
    traces: dict[str, list[str]] = {}
    sample_records: dict[tuple[str, str, RunConfig], dict[str, Any]] = {}
    case_records = 0

    for config in RunConfig:
        artifact_ref = f"{artifact_prefix}/{config.value}"
        records = _generate_config_records(
            rng=rng,
            config=config,
            old_model=old_model,
            new_model=new_model,
            task_set=task_set,
            model_offset=model_offset,
            task_offset=task_offset,
            cases_per_task_set=cases_per_task_set,
            comparison_id=comparison_id,
            run_id=run_id,
            artifact_ref=artifact_ref,
        )
        case_records += len(records)
        for record in records:
            sample_records.setdefault((comparison_id, task_set, config), record)
        _write_jsonl(
            root / "cases" / comparison_id / task_set / f"{config.value}.jsonl",
            records,
        )
        runs.append(
            _summary_run(
                records,
                config=config,
                old_model=old_model,
                new_model=new_model,
                task_set=task_set,
                artifact_ref=artifact_ref,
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
    summary_path = root / "summaries" / f"{comparison_id}-{task_set}.json"
    _write_json(summary_path, payload)
    return _TaskSetArtifacts(
        case_records=case_records,
        summary_runs=len(runs),
        summary_path=summary_path,
        summary_payload=payload,
        sample_records=sample_records,
    )


@dataclass
class _DatasetState:
    case_records: int = 0
    summary_runs: int = 0
    sample_records: dict[tuple[str, str, RunConfig], dict[str, Any]] = field(
        default_factory=dict
    )
    first_summary_path: Path | None = None
    first_summary_payload: dict[str, Any] | None = None
    second_summary_path: Path | None = None
    second_summary_payload: dict[str, Any] | None = None


def _model_offsets() -> dict[str, float]:
    return {
        model: (index - 1) * 0.015 for index, model in enumerate(_MODELS)
    }


def _task_offsets(task_sets: tuple[str, ...]) -> dict[str, float]:
    return {
        task_set: (index - 0.5) * 0.03
        for index, task_set in enumerate(task_sets)
    }


def _cyclic_comparisons() -> tuple[tuple[str, str], ...]:
    return tuple(
        (_MODELS[index], _MODELS[(index + 1) % len(_MODELS)])
        for index in range(len(_MODELS))
    )


def _comparison_id(old_model: str, new_model: str) -> str:
    return (
        f"upgrade-{old_model.removeprefix('model-')}-to-"
        f"{new_model.removeprefix('model-')}"
    )


def _accumulate_artifacts(
    state: _DatasetState, artifacts: _TaskSetArtifacts
) -> None:
    state.case_records += artifacts.case_records
    state.summary_runs += artifacts.summary_runs
    for key, record in artifacts.sample_records.items():
        state.sample_records.setdefault(key, record)
    if state.first_summary_payload is None:
        state.first_summary_path = artifacts.summary_path
        state.first_summary_payload = artifacts.summary_payload
    elif state.second_summary_payload is None:
        state.second_summary_path = artifacts.summary_path
        state.second_summary_payload = artifacts.summary_payload


def _generate_all_artifacts(
    *,
    root: Path,
    rng: random.Random,
    task_sets: tuple[str, ...],
    comparisons: tuple[tuple[str, str], ...],
    cases_per_task_set: int,
) -> _DatasetState:
    state = _DatasetState()
    model_offsets = _model_offsets()
    task_offsets = _task_offsets(task_sets)
    for old_model, new_model in comparisons:
        comparison_id = _comparison_id(old_model, new_model)
        for task_set in task_sets:
            artifacts = _generate_task_set_artifacts(
                root=root,
                rng=rng,
                old_model=old_model,
                new_model=new_model,
                comparison_id=comparison_id,
                task_set=task_set,
                model_offset=model_offsets[new_model],
                task_offset=task_offsets[task_set],
                cases_per_task_set=cases_per_task_set,
            )
            _accumulate_artifacts(state, artifacts)
    return state


def _write_anomalies(
    root: Path, state: _DatasetState, *, include_anomalies: bool
) -> tuple[int, int]:
    if not include_anomalies:
        return 0, 0
    dirty_cases = _write_dirty_cases(root, state.sample_records)
    dirty_summaries = _write_dirty_summaries(
        root,
        first_summary_path=state.first_summary_path,
        first_summary_payload=state.first_summary_payload,
        second_summary_path=state.second_summary_path,
        second_summary_payload=state.second_summary_payload,
    )
    return dirty_cases, dirty_summaries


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
    task_sets = _resolve_task_sets(
        task_sets,
        task_set_count=task_set_count,
        task_set_prefix=task_set_prefix,
    )
    root = Path(output_dir)
    root.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)
    comparisons = _cyclic_comparisons()
    state = _generate_all_artifacts(
        root=root,
        rng=rng,
        task_sets=task_sets,
        comparisons=comparisons,
        cases_per_task_set=cases_per_task_set,
    )
    dirty_cases, dirty_summaries = _write_anomalies(
        root, state, include_anomalies=include_anomalies
    )
    return GenerationResult(
        output_dir=root,
        seed=seed,
        models=_MODELS,
        comparisons=len(comparisons),
        task_sets=task_sets,
        cases_per_task_set=cases_per_task_set,
        case_records=state.case_records,
        summary_runs=state.summary_runs,
        dirty_case_records=dirty_cases,
        dirty_summary_runs=dirty_summaries,
    )


def _case_profile_values(
    rng: random.Random,
    profile: dict[str, float],
    *,
    quality_base: float,
    task_offset: float,
) -> tuple[float, bool, float, int, int, int, bool, bool]:
    quality = round(
        min(1.0, max(0.0, quality_base + rng.gauss(0.0, 0.04))), 6
    )
    success = rng.random() < profile["success"] + task_offset / 2
    cost = round(profile["cost"] * rng.uniform(0.85, 1.20), 6)
    latency = max(1, int(profile["latency"] * rng.uniform(0.80, 1.20)))
    tool_calls = max(0, int(round(profile["tools"] + rng.randint(-1, 2))))
    human = 1 if rng.random() < profile["human"] else 0
    regression = rng.random() < profile["regression"]
    safety = rng.random() < profile["safety"]
    return quality, success, cost, latency, tool_calls, human, regression, safety


def _synthetic_case_record(
    *,
    index: int,
    task_set: str,
    model: str,
    config: RunConfig,
    asset_version: str | None,
    workflow_version: str | None,
    values: tuple[float, bool, float, int, int, int, bool, bool],
    comparison_id: str,
    run_id: str,
    artifact_ref: str,
    old_model: str,
    new_model: str,
) -> dict[str, Any]:
    quality, success, cost, latency, tool_calls, human, regression, safety = values
    case_id = f"case-{index + 1:03d}"
    return {
        "task_set_id": task_set,
        "evaluator_id": _EVALUATOR_ID,
        "model_id": model,
        "config": config.value,
        "asset_version": asset_version,
        "workflow_version": workflow_version,
        "case_id": case_id,
        "success": success,
        "quality": quality,
        "cost_usd": cost,
        "latency_ms": latency,
        "tool_calls": tool_calls,
        "human_interventions": human,
        "regression": regression,
        "safety_violation": safety,
        "trace_ref": (
            f"trace/{comparison_id}/{task_set}/{config.value}/{case_id}"
        ),
        "artifact_ref": artifact_ref,
        "run_id": run_id,
        "comparison_id": comparison_id,
        "old_model_id": old_model,
        "new_model_id": new_model,
    }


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
    model = _model_for_config(config, old_model, new_model)
    is_old = config is RunConfig.OLD_MODEL_OLD_SKILL
    quality_base = profile["quality"] + (0.0 if is_old else model_offset) + task_offset
    asset_version = _asset_version_for(config)
    workflow_version = _workflow_version_for(config)
    records: list[dict[str, Any]] = []
    for index in range(cases_per_task_set):
        values = _case_profile_values(
            rng,
            profile,
            quality_base=quality_base,
            task_offset=task_offset,
        )
        records.append(
            _synthetic_case_record(
                index=index,
                task_set=task_set,
                model=model,
                config=config,
                asset_version=asset_version,
                workflow_version=workflow_version,
                values=values,
                comparison_id=comparison_id,
                run_id=run_id,
                artifact_ref=artifact_ref,
                old_model=old_model,
                new_model=new_model,
            )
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


def _write_first_summary_anomalies(
    root: Path,
    path: Path,
    payload: dict[str, Any],
) -> int:
    tampered = copy.deepcopy(payload)
    runs = tampered["comparison"]["runs"]
    target = next(
        run
        for run in runs
        if run["config"] == RunConfig.NEW_CORE_ADAPTER.value
    )
    target["metrics"]["quality"] = 0.99
    _write_json(path, tampered)
    latency = copy.deepcopy(tampered)
    latency_run = latency["comparison"]["runs"][0]
    latency_run["metrics"]["latency_p50_ms"] = 9_999
    latency_run["metrics"]["latency_p95_ms"] = 1
    _write_json(root / "summaries" / "zz-bad-latency-summary.json", latency)
    return 1


def _write_second_summary_anomalies(
    path: Path,
    payload: dict[str, Any],
) -> int:
    incomplete = copy.deepcopy(payload)
    runs = incomplete["comparison"]["runs"]
    incomplete["comparison"]["runs"] = [
        run
        for run in runs
        if run["config"] != RunConfig.NEW_CORE_ONLY.value
    ]
    _write_json(path, incomplete)
    return 1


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
        written += _write_first_summary_anomalies(
            root, first_summary_path, first_summary_payload
        )
    if second_summary_path is not None and second_summary_payload is not None:
        written += _write_second_summary_anomalies(
            second_summary_path, second_summary_payload
        )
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
