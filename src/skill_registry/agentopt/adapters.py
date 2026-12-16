"""Subprocess adapters for the Microsoft AgentOpt family."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol, cast

from pydantic import ValidationError

from skill_registry.agentopt.errors import AgentOptError
from skill_registry.agentopt.models import (
    EvaluatorOptimizationProposal,
    EvaluatorOptimizationRequest,
    SkillAnalysisReport,
    SkillAnalysisRequest,
    SkillGenerationProposal,
    SkillGenerationRequest,
)
from skill_registry.execution.harness import SubprocessHarness
from skill_registry.optimization.adapter import SubprocessOptimizer


class SkillAnalyzer(Protocol):
    """Analyzes one skill revision and returns a structured report."""

    @property
    def analyzer_id(self) -> str: ...

    def analyze(self, request: SkillAnalysisRequest) -> SkillAnalysisReport: ...


class SkillGenerator(Protocol):
    """Generates one complete candidate skill bundle."""

    @property
    def generator_id(self) -> str: ...

    def generate(
        self, request: SkillGenerationRequest
    ) -> SkillGenerationProposal: ...


class EvaluatorOptimizer(Protocol):
    """Proposes an improved reusable evaluator spec."""

    @property
    def optimizer_id(self) -> str: ...

    def optimize(
        self, request: EvaluatorOptimizationRequest
    ) -> EvaluatorOptimizationProposal: ...


def _validated_command(command: Sequence[str], label: str) -> tuple[str, ...]:
    if not command or not all(part.strip() for part in command):
        raise ValueError(f"{label} command must be a non-empty argument list")
    return tuple(command)


def _validated_timeout(timeout_seconds: float, label: str) -> float:
    if timeout_seconds <= 0:
        raise ValueError(f"{label} timeout must be positive")
    return timeout_seconds


def _resolved_id(identifier: str | None, command: Sequence[str]) -> str:
    return identifier or command[0]


def _invoke_json(
    command: Sequence[str],
    payload: Mapping[str, Any],
    *,
    label: str,
    timeout_seconds: float,
    working_directory: Path | None,
) -> dict[str, Any]:
    try:
        completed = subprocess.run(
            list(command),
            input=json.dumps(payload, sort_keys=True, allow_nan=False),
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            cwd=None if working_directory is None else str(working_directory),
        )
    except FileNotFoundError as exc:
        raise AgentOptError(f"{label} command {command[0]!r} was not found") from exc
    except subprocess.TimeoutExpired as exc:
        raise AgentOptError(f"{label} exceeded {timeout_seconds:g}s") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise AgentOptError(
            f"{label} exited {completed.returncode}: {detail or 'no output'}"
        )
    stdout = completed.stdout.strip()
    if not stdout:
        raise AgentOptError(f"{label} printed nothing")
    try:
        parsed: Any = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise AgentOptError(f"{label} output is not JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise AgentOptError(f"{label} output must be a JSON object")
    return cast(dict[str, Any], parsed)


class SkillLensAnalyzer:
    """Runs an external SkillLens wrapper over stdin/stdout JSON."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        analyzer_id: str | None = None,
        timeout_seconds: float = 600,
        working_directory: Path | None = None,
    ) -> None:
        self._command = _validated_command(command, "SkillLens")
        self._timeout = _validated_timeout(timeout_seconds, "SkillLens")
        self._analyzer_id = _resolved_id(analyzer_id, self._command)
        self._working_directory = working_directory

    @property
    def analyzer_id(self) -> str:
        return self._analyzer_id

    def analyze(self, request: SkillAnalysisRequest) -> SkillAnalysisReport:
        payload = _invoke_json(
            self._command,
            request.model_dump(mode="json"),
            label="SkillLens",
            timeout_seconds=self._timeout,
            working_directory=self._working_directory,
        )
        try:
            report = SkillAnalysisReport.model_validate(payload)
        except ValidationError as exc:
            raise AgentOptError(f"SkillLens report is invalid: {exc}") from exc
        if (
            report.asset_name != request.asset_name
            or report.base_version != request.base_version
        ):
            raise AgentOptError(
                "SkillLens report asset does not match the analyzed revision"
            )
        return report


class Resource2SkillGenerator:
    """Runs an external Resource2Skill wrapper over stdin/stdout JSON."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        generator_id: str | None = None,
        timeout_seconds: float = 600,
        working_directory: Path | None = None,
    ) -> None:
        self._command = _validated_command(command, "Resource2Skill")
        self._timeout = _validated_timeout(timeout_seconds, "Resource2Skill")
        self._generator_id = _resolved_id(generator_id, self._command)
        self._working_directory = working_directory

    @property
    def generator_id(self) -> str:
        return self._generator_id

    def generate(
        self, request: SkillGenerationRequest
    ) -> SkillGenerationProposal:
        payload = _invoke_json(
            self._command,
            request.model_dump(mode="json"),
            label="Resource2Skill",
            timeout_seconds=self._timeout,
            working_directory=self._working_directory,
        )
        try:
            proposal = SkillGenerationProposal.model_validate(payload)
        except ValidationError as exc:
            raise AgentOptError(
                f"Resource2Skill proposal is invalid: {exc}"
            ) from exc
        if proposal.skill_name != request.skill_name:
            raise AgentOptError(
                "Resource2Skill proposal skill_name does not match the request"
            )
        if (
            request.version is not None
            and proposal.version is not None
            and proposal.version != request.version
        ):
            raise AgentOptError(
                "Resource2Skill proposal version does not match the request"
            )
        return proposal


class EvalOptOptimizer:
    """Runs an external EvalOpt wrapper over stdin/stdout JSON."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        optimizer_id: str | None = None,
        timeout_seconds: float = 600,
        working_directory: Path | None = None,
    ) -> None:
        self._command = _validated_command(command, "EvalOpt")
        self._timeout = _validated_timeout(timeout_seconds, "EvalOpt")
        self._optimizer_id = _resolved_id(optimizer_id, self._command)
        self._working_directory = working_directory

    @property
    def optimizer_id(self) -> str:
        return self._optimizer_id

    def optimize(
        self, request: EvaluatorOptimizationRequest
    ) -> EvaluatorOptimizationProposal:
        payload = _invoke_json(
            self._command,
            request.model_dump(mode="json"),
            label="EvalOpt",
            timeout_seconds=self._timeout,
            working_directory=self._working_directory,
        )
        try:
            proposal = EvaluatorOptimizationProposal.model_validate(payload)
        except ValidationError as exc:
            raise AgentOptError(f"EvalOpt proposal is invalid: {exc}") from exc
        if proposal.task_set_id != request.task_set.task_set_id:
            raise AgentOptError(
                "EvalOpt proposal task_set_id does not match the request"
            )
        return proposal


class SkillOptOptimizer(SubprocessOptimizer):
    """SkillOpt is the mainline skill optimizer; wrapper stays external."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        optimizer_id: str = "skill-opt",
        timeout_seconds: float = 600,
        working_directory: Path | None = None,
    ) -> None:
        super().__init__(
            command,
            optimizer_id=optimizer_id,
            timeout_seconds=timeout_seconds,
            working_directory=working_directory,
        )


class SkillOptSleepOptimizer(SubprocessOptimizer):
    """SkillOpt-Sleep handles offline experience replay via the same contract."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        optimizer_id: str = "skillopt-sleep",
        timeout_seconds: float = 600,
        working_directory: Path | None = None,
    ) -> None:
        super().__init__(
            command,
            optimizer_id=optimizer_id,
            timeout_seconds=timeout_seconds,
            working_directory=working_directory,
        )


class FreeHandHarness(SubprocessHarness):
    """FreeHand provides harness comparison through the external harness seam."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        harness_id: str = "freehand",
        timeout_seconds: float = 600,
        working_directory: Path | None = None,
    ) -> None:
        super().__init__(
            command,
            harness_id=harness_id,
            timeout_seconds=timeout_seconds,
            working_directory=working_directory,
        )
