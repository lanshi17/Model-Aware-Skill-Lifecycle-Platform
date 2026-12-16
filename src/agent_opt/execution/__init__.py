"""Execution Plane: harness adapters, replay, and upgrade comparisons."""

from agent_opt.execution.harness import Harness, HarnessError, SubprocessHarness
from agent_opt.execution.models import (
    HarnessOutcome,
    HarnessRequest,
    TaskCase,
    TaskSet,
)
from agent_opt.execution.records import EvaluationCaseRecord, write_case_records
from agent_opt.execution.replay import (
    CaseOutcome,
    ReplayResult,
    aggregate,
    nearest_rank_percentile,
    replay,
)
from agent_opt.execution.tasksets import TaskSetError, load_task_set
from agent_opt.execution.upgrade import (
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
