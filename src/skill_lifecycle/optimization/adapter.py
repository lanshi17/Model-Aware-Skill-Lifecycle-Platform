"""Optimizer adapters: the seam between the platform and SkillOpt/GEPA wrappers."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Protocol

from pydantic import ValidationError

from skill_lifecycle.domain.errors import LifecycleError
from skill_lifecycle.optimization.models import (
    OptimizationProposal,
    OptimizerRequest,
)


class OptimizationError(LifecycleError):
    """An external optimizer failed or returned an invalid proposal."""


class Optimizer(Protocol):
    """Proposes complete candidate bundles; it never publishes releases."""

    @property
    def optimizer_id(self) -> str: ...

    def propose(self, request: OptimizerRequest) -> OptimizationProposal: ...


def _validated_command(command: Sequence[str], label: str) -> tuple[str, ...]:
    if not command or not all(part for part in command):
        raise ValueError(f"{label} command must be a non-empty argument list")
    return tuple(command)


def _validated_timeout(timeout_seconds: float) -> float:
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    return timeout_seconds


def _resolved_id(identifier: str | None, command: Sequence[str]) -> str:
    return identifier or command[0]


class SubprocessOptimizer:
    """Runs a configured optimizer CLI with one JSON object on stdin/stdout.

    The wrapper around SkillOpt, GEPA, or another optimizer prints a JSON object
    matching ``OptimizationProposal`` and exits zero. The platform validates the
    proposal and stages it as a pending candidate; it never promotes it.
    """

    def __init__(
        self,
        command: Sequence[str],
        *,
        optimizer_id: str | None = None,
        timeout_seconds: float = 600,
        working_directory: Path | None = None,
    ) -> None:
        validated_command = _validated_command(command, "optimizer")
        validated_timeout = _validated_timeout(timeout_seconds)
        self._command = validated_command
        self._optimizer_id = _resolved_id(optimizer_id, validated_command)
        self._timeout = validated_timeout
        self._working_directory = working_directory

    @property
    def optimizer_id(self) -> str:
        return self._optimizer_id

    def _invoke(
        self, request: OptimizerRequest
    ) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                list(self._command),
                input=request.model_dump_json(),
                capture_output=True,
                text=True,
                timeout=self._timeout,
                cwd=None
                if self._working_directory is None
                else str(self._working_directory),
            )
        except FileNotFoundError as exc:
            raise OptimizationError(
                f"optimizer command {self._command[0]!r} was not found"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise OptimizationError(
                f"optimizer exceeded {self._timeout:g}s for "
                f"{request.asset_kind.value}/{request.asset_name}@{request.base_version}"
            ) from exc

    def propose(self, request: OptimizerRequest) -> OptimizationProposal:
        return self._decode_proposal(self._invoke(request), request)

    def _require_optimizer_output(
        self,
        completed: subprocess.CompletedProcess[str],
        request: OptimizerRequest,
    ) -> str:
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout).strip()
            raise OptimizationError(
                f"optimizer exited {completed.returncode} for "
                f"{request.asset_kind.value}/{request.asset_name}: "
                f"{detail or 'no output'}"
            )
        stdout = completed.stdout.strip()
        if not stdout:
            raise OptimizationError(
                f"optimizer printed nothing for "
                f"{request.asset_kind.value}/{request.asset_name}"
            )
        return stdout

    def _require_payload_object(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise OptimizationError("optimizer output must be a JSON object")
        return payload

    def _proposal_payload(
        self,
        completed: subprocess.CompletedProcess[str],
        request: OptimizerRequest,
    ) -> dict[str, Any]:
        stdout = self._require_optimizer_output(completed, request)
        try:
            payload: Any = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise OptimizationError(f"optimizer output is not JSON: {exc}") from exc
        return self._require_payload_object(payload)

    def _build_proposal(self, payload: dict[str, Any]) -> OptimizationProposal:
        payload.setdefault("optimizer_id", self._optimizer_id)
        try:
            return OptimizationProposal.model_validate(payload)
        except ValidationError as exc:
            raise OptimizationError(f"optimizer proposal is invalid: {exc}") from exc

    def _decode_proposal(
        self,
        completed: subprocess.CompletedProcess[str],
        request: OptimizerRequest,
    ) -> OptimizationProposal:
        return self._build_proposal(self._proposal_payload(completed, request))
