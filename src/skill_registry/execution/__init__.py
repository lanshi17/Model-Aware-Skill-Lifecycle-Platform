"""Execution Plane: harness adapters, replay, and upgrade comparisons."""

from skill_registry.execution.harness import Harness, HarnessError, SubprocessHarness
from skill_registry.execution.models import (
    HarnessOutcome,
    HarnessRequest,
    TaskCase,
    TaskSet,
)
from skill_registry.execution.records import EvaluationCaseRecord, write_case_records
from skill_registry.execution.replay import (
    CaseOutcome,
    ReplayResult,
    aggregate,
    nearest_rank_percentile,
    replay,
)
from skill_registry.execution.tasksets import TaskSetError, load_task_set
from skill_registry.execution.upgrade import (
    ExecutionError,
    UpgradePlan,
    UpgradeResult,
    UpgradeRunner,
)

__all__ = [
    "CaseOutcome",
    "EvaluationCaseRecord",
    "ExecutionError",
    "Harness",
    "HarnessError",
    "HarnessOutcome",
    "HarnessRequest",
    "ReplayResult",
    "SubprocessHarness",
    "TaskCase",
    "TaskSet",
    "TaskSetError",
    "UpgradePlan",
    "UpgradeResult",
    "UpgradeRunner",
    "aggregate",
    "load_task_set",
    "nearest_rank_percentile",
    "replay",
    "write_case_records",
]
