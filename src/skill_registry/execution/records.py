"""Case-level evaluation records written by ``evaluate --records-dir``."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from skill_registry.domain.evaluation import RunConfig
from skill_registry.domain.types import SemVer

_RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")
EVALUATION_META_FILENAME = "evaluation.meta"


class EvaluationCaseRecord(BaseModel):
    """One case outcome together with the run dimensions that identify it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task_set_id: str = Field(min_length=1)
    evaluator_id: str = Field(min_length=1)
    model_id: str = Field(min_length=1)
    config: RunConfig
    asset_version: SemVer | None = None
    workflow_version: SemVer | None = None
    case_id: str = Field(min_length=1)
    success: bool
    quality: float = Field(ge=0, le=1)
    cost_usd: float = Field(ge=0)
    latency_ms: int = Field(ge=0)
    tool_calls: int = Field(ge=0)
    human_interventions: int = Field(ge=0)
    regression: bool
    safety_violation: bool
    trace_ref: str | None = None
    artifact_ref: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    comparison_id: str | None = None
    old_model_id: str | None = None
    new_model_id: str | None = None


def validate_run_id(run_id: str) -> str:
    """Allow the generated run id to be used as one directory name."""
    if not _RUN_ID_PATTERN.fullmatch(run_id):
        raise ValueError("run id may contain only letters, digits, '.', '_' and '-'")
    return run_id


def write_case_records(
    records_by_config: Mapping[RunConfig, tuple[EvaluationCaseRecord, ...]],
    records_dir: Path,
    *,
    run_id: str,
    metadata: Mapping[str, str] | None = None,
) -> Path:
    """Write one JSONL file per configuration under ``<records-dir>/<run-id>/``."""
    validate_run_id(run_id)
    run_dir = records_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    for config in RunConfig:
        records = records_by_config.get(config, ())
        path = run_dir / f"{config.value}.jsonl"
        with path.open("w", encoding="utf-8", newline="\n") as handle:
            for record in records:
                handle.write(record.model_dump_json())
                handle.write("\n")
    if metadata:
        (run_dir / EVALUATION_META_FILENAME).write_text(
            json.dumps(
                dict(metadata),
                sort_keys=True,
                allow_nan=False,
            )
            + "\n",
            encoding="utf-8",
        )
    return run_dir
