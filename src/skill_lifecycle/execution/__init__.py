"""Execution Plane: harness adapters, replay, and upgrade comparisons."""

from skill_lifecycle.execution.harness import Harness, HarnessError, SubprocessHarness
from skill_lifecycle.execution.models import (
    HarnessOutcome,
    HarnessRequest,
    TaskCase,
    TaskSet,
)
from skill_lifecycle.execution.replay import ReplayResult, aggregate, replay
from skill_lifecycle.execution.tasksets import TaskSetError, load_task_set
from skill_lifecycle.execution.upgrade import (
    ExecutionError,
    UpgradePlan,
    UpgradeResult,
    UpgradeRunner,
)

__all__ = [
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
    "replay",
]
