"""Harness adapters: the seam between the platform and existing runtimes."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Protocol

from pydantic import ValidationError

from skill_lifecycle.domain.errors import LifecycleError
from skill_lifecycle.execution.models import HarnessOutcome, HarnessRequest


class HarnessError(LifecycleError):
    """An external harness could not complete a request."""


class Harness(Protocol):
    """Executes one request; implementations wrap Codex, Claude Code, etc."""

    @property
    def harness_id(self) -> str: ...

    def run(self, request: HarnessRequest) -> HarnessOutcome: ...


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


class SubprocessHarness:
    """Runs a configured CLI and exchanges one JSON object over stdin/stdout.

    The command must print exactly one JSON object matching HarnessOutcome and
    exit zero. Pointing it at a harness wrapper keeps this adapter boring: the
    platform never reimplements an agent runtime.
    """

    def __init__(
        self,
        command: Sequence[str],
        *,
        harness_id: str | None = None,
        timeout_seconds: float = 600,
        working_directory: Path | None = None,
    ) -> None:
        validated_command = _validated_command(command, "harness")
        validated_timeout = _validated_timeout(timeout_seconds)
        self._command = validated_command
        self._harness_id = _resolved_id(harness_id, validated_command)
        self._timeout = validated_timeout
        self._working_directory = working_directory

    @property
    def harness_id(self) -> str:
        return self._harness_id

    def _invoke(
        self, request: HarnessRequest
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
            raise HarnessError(
                f"harness command {self._command[0]!r} was not found"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise HarnessError(
                f"harness exceeded {self._timeout:g}s for task {request.task_id!r}"
            ) from exc

    def run(self, request: HarnessRequest) -> HarnessOutcome:
        return _decode_harness_outcome(self._invoke(request), request)


def _require_harness_output(
    completed: subprocess.CompletedProcess[str],
    request: HarnessRequest,
) -> str:
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise HarnessError(
            f"harness exited {completed.returncode} for task "
            f"{request.task_id!r}: {detail or 'no output'}"
        )
    stdout = completed.stdout.strip()
    if not stdout:
        raise HarnessError(
            f"harness printed nothing for task {request.task_id!r}"
        )
    return stdout


def _decode_harness_json(stdout: str, request: HarnessRequest) -> Any:
    try:
        return json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise HarnessError(
            f"harness output for task {request.task_id!r} is not JSON: {exc}"
        ) from exc


def _parse_harness_payload(
    completed: subprocess.CompletedProcess[str],
    request: HarnessRequest,
) -> Any:
    stdout = _require_harness_output(completed, request)
    return _decode_harness_json(stdout, request)


def _validate_harness_outcome(
    payload: Any,
    request: HarnessRequest,
) -> HarnessOutcome:
    if not isinstance(payload, dict):
        raise HarnessError(
            f"harness output for task {request.task_id!r} must be an object"
        )
    try:
        return HarnessOutcome.model_validate(payload)
    except ValidationError as exc:
        raise HarnessError(
            f"harness outcome for task {request.task_id!r} is invalid: {exc}"
        ) from exc


def _decode_harness_outcome(
    completed: subprocess.CompletedProcess[str],
    request: HarnessRequest,
) -> HarnessOutcome:
    payload = _parse_harness_payload(completed, request)
    return _validate_harness_outcome(payload, request)
