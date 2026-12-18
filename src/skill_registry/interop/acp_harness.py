"""ACP v1 (Agent Client Protocol) harness for ``evaluate``.

The harness implements the existing :class:`~skill_registry.execution.harness.Harness`
protocol by driving a real Agent subprocess over newline-delimited JSON-RPC
2.0 on stdio. ACP does not define scoring, so a separate grader command is
mandatory and receives the run artifacts over the documented JSON protocol.
"""

from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
)

from skill_registry import __version__
from skill_registry.execution.harness import HarnessError
from skill_registry.execution.models import HarnessOutcome, HarnessRequest
from skill_registry.execution.upgrade import ExecutionError

_MAX_FINAL_TEXT_BYTES = 16 * 1024
_MAX_STDERR_BYTES = 16 * 1024
_MAX_STDOUT_MESSAGE_BYTES = 1024 * 1024
_PROTOCOL_VERSION = 1


class PermissionPolicy(StrEnum):
    """How the ACP client answers ``session/request_permission`` requests."""

    DENY = "deny"
    ALLOW_SESSION = "allow-session"


class AcpToolCallSummary(BaseModel):
    """One distinct tool call observed through ``session/update``."""

    model_config = ConfigDict(extra="forbid")

    name: str
    status: str = ""


class AcpResult(BaseModel):
    """ACP-side artifacts handed to the grader and stored in traces."""

    model_config = ConfigDict(extra="forbid")

    stop_reason: str
    final_text: str
    tool_calls: tuple[AcpToolCallSummary, ...] = ()
    usage: Mapping[str, Any] = Field(default_factory=dict)
    duration_ms: int = Field(ge=0)


class GraderRequest(BaseModel):
    """One grader subprocess input object."""

    model_config = ConfigDict(extra="forbid")

    request: HarnessRequest
    acp: AcpResult


class GraderVerdict(BaseModel):
    """Structured quality verdict returned by a grader subprocess."""

    model_config = ConfigDict(extra="forbid")

    success: bool
    quality: float = Field(ge=0, le=1)
    regression: bool = False
    safety_violation: bool = False
    cost_usd: float | None = Field(default=None, ge=0)
    reason: str | None = None


class GraderLike(Protocol):
    """Contract shared by single and aggregated ACP graders."""

    def grade(self, request: GraderRequest) -> GraderVerdict: ...


class Grader:
    """Runs an external grader with one JSON object on stdin/stdout."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        timeout_seconds: float = 120,
        working_directory: Path | None = None,
    ) -> None:
        if not command or not all(part.strip() for part in command):
            raise ValueError("grader command must be a non-empty argument list")
        if timeout_seconds <= 0:
            raise ValueError("grader timeout must be positive")
        self._command = tuple(command)
        self._timeout = timeout_seconds
        self._working_directory = working_directory

    @property
    def command(self) -> tuple[str, ...]:
        return self._command

    def grade(self, request: GraderRequest) -> GraderVerdict:
        try:
            completed = subprocess.run(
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
                f"grader command {self._command[0]!r} was not found"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise HarnessError(
                f"grader exceeded {self._timeout:g}s for task "
                f"{request.request.task_id!r}"
            ) from exc
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout).strip()
            raise HarnessError(
                f"grader exited {completed.returncode} for task "
                f"{request.request.task_id!r}: {detail or 'no output'}"
            )
        stdout = completed.stdout.strip()
        if not stdout:
            raise HarnessError(
                f"grader printed nothing for task {request.request.task_id!r}"
            )
        try:
            payload: Any = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise HarnessError(
                f"grader output for task {request.request.task_id!r} "
                f"is not JSON: {exc}"
            ) from exc
        if not isinstance(payload, dict):
            raise HarnessError(
                f"grader output for task {request.request.task_id!r} "
                "must be an object"
            )
        try:
            return GraderVerdict.model_validate(payload)
        except ValidationError as exc:
            raise HarnessError(
                f"grader verdict for task {request.request.task_id!r} "
                f"is invalid: {exc}"
            ) from exc


def _aggregate_verdicts(verdicts: Sequence[GraderVerdict]) -> GraderVerdict:
    costs = [
        verdict.cost_usd
        for verdict in verdicts
        if verdict.cost_usd is not None
    ]
    reasons = [
        f"grader-{index}: {verdict.reason}"
        for index, verdict in enumerate(verdicts, start=1)
        if verdict.reason
    ]
    return GraderVerdict(
        success=all(verdict.success for verdict in verdicts),
        quality=sum(verdict.quality for verdict in verdicts) / len(verdicts),
        regression=any(verdict.regression for verdict in verdicts),
        safety_violation=any(
            verdict.safety_violation for verdict in verdicts
        ),
        cost_usd=sum(costs) if costs else None,
        reason="; ".join(reasons) if reasons else None,
    )


class MultiGrader:
    """Aggregate several grader subprocesses into one conservative verdict.

    ``success`` requires every grader to pass; ``quality`` is the arithmetic
    mean; regression/safety flags are OR-ed; costs are summed when any grader
    reports one. A failure in any grader aborts the verdict with HarnessError.
    """

    def __init__(self, graders: Sequence[GraderLike]) -> None:
        if not graders:
            raise ValueError("MultiGrader requires at least one grader")
        self._graders = tuple(graders)

    @property
    def graders(self) -> tuple[GraderLike, ...]:
        return self._graders

    def grade(self, request: GraderRequest) -> GraderVerdict:
        return _aggregate_verdicts(
            [grader.grade(request) for grader in self._graders]
        )


def _truncate_utf8(text: str, limit: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return encoded[:limit].decode("utf-8", errors="ignore")


def _trace_component(value: str) -> str:
    cleaned = value.replace("/", "_").replace("\\", "_").strip()
    if not cleaned or cleaned in {".", ".."}:
        return "_"
    return cleaned


@dataclass
class _AcpState:
    final_parts: list[str]
    tool_calls: dict[str, dict[str, str]]
    usage: dict[str, Any]
    permission_denials: int = 0
    permission_allowances: int = 0


class _AgentProcess:
    """Line-oriented JSON-RPC transport over a subprocess' stdio."""

    def __init__(self, command: Sequence[str], cwd: Path | None) -> None:
        try:
            self.process = subprocess.Popen(
                list(command),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                cwd=None if cwd is None else str(cwd),
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            raise HarnessError(
                f"ACP agent command {command[0]!r} was not found"
            ) from exc
        except OSError as exc:
            raise HarnessError(f"could not start ACP agent: {exc}") from exc
        self._lines: queue.Queue[str | HarnessError | None] = queue.Queue()
        self._stderr = ""
        self._stderr_lock = threading.Lock()
        self._stdout_thread = threading.Thread(
            target=self._read_stdout, daemon=True
        )
        self._stderr_thread = threading.Thread(
            target=self._read_stderr, daemon=True
        )
        self._stdout_thread.start()
        self._stderr_thread.start()

    def _read_stdout(self) -> None:
        stdout = self.process.stdout
        if stdout is None:
            self._lines.put(None)
            return
        try:
            while True:
                line = stdout.readline(_MAX_STDOUT_MESSAGE_BYTES + 1)
                if not line:
                    break
                if len(line.encode("utf-8")) > _MAX_STDOUT_MESSAGE_BYTES:
                    self._lines.put(
                        HarnessError(
                            "ACP agent message exceeds "
                            f"{_MAX_STDOUT_MESSAGE_BYTES} bytes"
                        )
                    )
                    return
                self._lines.put(line)
        finally:
            self._lines.put(None)

    def _read_stderr(self) -> None:
        stderr = self.process.stderr
        if stderr is None:
            return
        while True:
            chunk = stderr.read(4096)
            if not chunk:
                return
            with self._stderr_lock:
                self._stderr = _truncate_utf8(
                    self._stderr + chunk, _MAX_STDERR_BYTES
                )

    def stderr_text(self) -> str:
        with self._stderr_lock:
            return self._stderr.strip()

    def send(self, payload: Mapping[str, Any]) -> None:
        stdin = self.process.stdin
        if stdin is None:
            raise HarnessError("ACP agent stdin is unavailable")
        try:
            stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise HarnessError(
                "ACP agent closed its stdin unexpectedly"
            ) from exc

    def next_line(self, deadline: float, task_id: str) -> str:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise HarnessError(f"ACP agent timed out on task {task_id!r}")
        try:
            line = self._lines.get(timeout=remaining)
        except queue.Empty as exc:
            raise HarnessError(
                f"ACP agent timed out on task {task_id!r}"
            ) from exc
        if isinstance(line, HarnessError):
            raise line
        if line is None:
            detail = self.stderr_text()
            code = self.process.poll()
            raise HarnessError(
                f"ACP agent exited before completing task {task_id!r}"
                f" (exit {code}): {detail or 'no stderr'}"
            )
        return line

    def _kill_group(self, sig: int) -> None:
        try:
            os.killpg(os.getpgid(self.process.pid), sig)
        except (ProcessLookupError, PermissionError):
            return

    def close(self) -> None:
        try:
            if self.process.stdin is not None:
                self.process.stdin.close()
        except OSError:
            pass
        try:
            self.process.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            self._kill_group(signal.SIGTERM)
            try:
                self.process.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                self._kill_group(signal.SIGKILL)
                with suppress(subprocess.TimeoutExpired):
                    self.process.wait(timeout=1.0)
        self._stdout_thread.join(timeout=0.2)
        self._stderr_thread.join(timeout=0.2)
        for stream in (self.process.stdout, self.process.stderr):
            if stream is not None:
                with suppress(OSError):
                    stream.close()

    def kill(self) -> None:
        self._kill_group(signal.SIGKILL)
        with suppress(subprocess.TimeoutExpired):
            self.process.wait(timeout=1.0)


class _AcpSession:
    """Sends requests and dispatches incoming ACP notifications/requests."""

    def __init__(
        self,
        process: _AgentProcess,
        *,
        deadline: float,
        task_id: str,
        policy: PermissionPolicy,
    ) -> None:
        self._process = process
        self._deadline = deadline
        self._task_id = task_id
        self._policy = policy
        self._next_id = 1
        self.state = _AcpState(
            final_parts=[],
            tool_calls={},
            usage={},
        )

    def request(
        self, method: str, params: Mapping[str, Any]
    ) -> dict[str, Any]:
        request_id = self._next_id
        self._next_id += 1
        self._process.send(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                "params": params,
            }
        )
        while True:
            line = self._process.next_line(self._deadline, self._task_id)
            message = self._decode(line)
            if "id" in message and "method" not in message:
                if message.get("id") != request_id:
                    continue
                return _response_result(message, method)
            method_name = message.get("method")
            if not isinstance(method_name, str):
                raise HarnessError(
                    f"ACP agent sent an invalid JSON-RPC message: {line.strip()}"
                )
            if "id" in message:
                self._answer_request(
                    message.get("id"), method_name, message.get("params")
                )
            else:
                self._notification(method_name, message.get("params"))

    def notify(self, method: str, params: Mapping[str, Any]) -> None:
        self._process.send(
            {
                "jsonrpc": "2.0",
                "method": method,
                "params": params,
            }
        )

    def _decode(self, line: str) -> dict[str, Any]:
        try:
            payload: Any = json.loads(line)
        except json.JSONDecodeError as exc:
            raise HarnessError(
                f"ACP agent sent invalid JSON: {exc}"
            ) from exc
        if not isinstance(payload, dict):
            raise HarnessError("ACP agent message must be a JSON object")
        return payload

    def _notification(
        self, method: str, params: Any
    ) -> None:
        if method == "session/update" and isinstance(params, dict):
            update = params.get("update")
            if isinstance(update, dict):
                self._apply_update(update)
            elif isinstance(params.get("sessionUpdate"), str):
                self._apply_update(params)

    def _apply_update(self, update: Mapping[str, Any]) -> None:
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            content = update.get("content")
            if (
                isinstance(content, dict)
                and content.get("type") == "text"
                and isinstance(content.get("text"), str)
            ):
                self.state.final_parts.append(str(content["text"]))
        if kind in {"tool_call", "tool_call_update"}:
            call_id = update.get("toolCallId")
            if isinstance(call_id, str) and call_id.strip():
                existing = self.state.tool_calls.get(
                    call_id, {"name": "", "status": ""}
                )
                name = (
                    update.get("title")
                    or update.get("kind")
                    or update.get("name")
                    or existing["name"]
                    or call_id
                )
                status = (
                    update.get("status")
                    or existing["status"]
                    or "pending"
                )
                self.state.tool_calls[call_id] = {
                    "name": str(name),
                    "status": str(status),
                }
        usage = update.get("usage")
        if isinstance(usage, dict):
            self.state.usage = _json_mapping(usage)
        elif kind == "usage_update":
            self.state.usage = _json_mapping(
                {
                    key: value
                    for key, value in update.items()
                    if key != "sessionUpdate"
                }
            )

    def _answer_request(
        self, request_id: Any, method: str, params: Any
    ) -> None:
        if method == "session/request_permission" and isinstance(params, dict):
            result = self._permission_result(params)
            self._process.send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": result,
                }
            )
            return
        self._process.send(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {
                    "code": -32601,
                    "message": f"Method not found: {method}",
                },
            }
        )

    def _permission_result(
        self, params: Mapping[str, Any]
    ) -> dict[str, Any]:
        options = params.get("options")
        entries = [
            option
            for option in options
            if isinstance(option, dict)
        ] if isinstance(options, list) else []
        if self._policy is PermissionPolicy.DENY:
            self.state.permission_denials += 1
            selected = _select_option(entries, allow=False)
            if selected is None:
                return {"outcome": {"outcome": "cancelled"}}
            return {
                "outcome": {
                    "outcome": "selected",
                    "optionId": selected,
                }
            }
        selected = _select_option(entries, allow=True)
        if selected is None:
            return {"outcome": {"outcome": "cancelled"}}
        self.state.permission_allowances += 1
        return {
            "outcome": {
                "outcome": "selected",
                "optionId": selected,
            }
        }


def _json_mapping(value: Mapping[str, Any]) -> dict[str, Any]:
    try:
        normalized: Any = json.loads(
            json.dumps(dict(value), sort_keys=True, allow_nan=False)
        )
    except (TypeError, ValueError):
        return {}
    if not isinstance(normalized, dict):
        return {}
    result: dict[str, Any] = {}
    for key, item in normalized.items():
        result[str(key)] = item
    return result


def _option_id(option: Mapping[str, Any]) -> str | None:
    option_id = option.get("optionId")
    if isinstance(option_id, str) and option_id.strip():
        return option_id
    return None


def _select_option(
    options: Sequence[Mapping[str, Any]], *, allow: bool
) -> str | None:
    wanted = (
        ("allow_once", "allow_always")
        if allow
        else ("reject_once", "reject_always")
    )
    for kind in wanted:
        for option in options:
            if option.get("kind") == kind:
                option_id = _option_id(option)
                if option_id is not None:
                    return option_id
    needle = "allow" if allow else "reject"
    for option in options:
        for key in ("kind", "name", "optionId"):
            value = option.get(key)
            if isinstance(value, str) and needle in value.lower():
                option_id = _option_id(option)
                if option_id is not None:
                    return option_id
    return None


def _response_result(
    message: Mapping[str, Any], method: str
) -> dict[str, Any]:
    error = message.get("error")
    if isinstance(error, dict):
        detail = error.get("message")
        raise HarnessError(
            f"ACP {method} failed: {detail or error}"
        )
    result = message.get("result")
    if not isinstance(result, dict):
        raise HarnessError(f"ACP {method} returned a non-object result")
    return result


class AcpHarness:
    """Implements the Harness protocol using an ACP v1 agent subprocess."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        harness_id: str | None = None,
        timeout_seconds: float = 600,
        working_directory: Path | None = None,
        grader: GraderLike | None = None,
        permission_policy: PermissionPolicy = PermissionPolicy.DENY,
    ) -> None:
        if not command or not all(part.strip() for part in command):
            raise ValueError("harness command must be a non-empty argument list")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self._command = tuple(command)
        self._harness_id = harness_id or command[0]
        self._timeout = timeout_seconds
        self._working_directory = working_directory
        self._grader = grader
        self._permission_policy = PermissionPolicy(permission_policy)
        self._variant: str | None = None

    @property
    def harness_id(self) -> str:
        return self._harness_id

    @property
    def permission_policy(self) -> PermissionPolicy:
        return self._permission_policy

    @contextmanager
    def variant_scope(self, variant: str) -> Iterator[None]:
        """Namespace trace refs for one evaluate configuration variant."""
        previous = self._variant
        self._variant = variant
        try:
            yield
        finally:
            self._variant = previous

    def run(self, request: HarnessRequest) -> HarnessOutcome:
        if self._grader is None:
            raise ExecutionError(
                "ACP harness requires --grader-command; ACP does not define scoring"
            )
        deadline = time.monotonic() + self._timeout
        cwd = (
            Path(request.workdir)
            if request.workdir is not None
            else self._working_directory
        )
        process = _AgentProcess(self._command, cwd)
        session: _AcpSession | None = None
        session_id: str | None = None
        try:
            session = _AcpSession(
                process,
                deadline=deadline,
                task_id=request.task_id,
                policy=self._permission_policy,
            )
            initialize_result = session.request(
                "initialize",
                {
                    "protocolVersion": _PROTOCOL_VERSION,
                    "clientCapabilities": {},
                    "clientInfo": {
                        "name": "skill-registry",
                        "version": __version__,
                    },
                },
            )
            supports_close = _supports_session_close(initialize_result)
            cwd_text = str(Path(cwd or Path.cwd()).resolve())
            new_session = session.request(
                "session/new",
                {"cwd": cwd_text, "mcpServers": []},
            )
            session_id_value = new_session.get("sessionId")
            if (
                not isinstance(session_id_value, str)
                or not session_id_value.strip()
            ):
                raise HarnessError("ACP session/new did not return a sessionId")
            session_id = session_id_value
            prompt_request = _prompt_request(session_id, request)
            started = time.monotonic()
            prompt_result = session.request("session/prompt", prompt_request)
            latency_ms = max(0, int(round((time.monotonic() - started) * 1000)))
            stop_reason = prompt_result.get("stopReason")
            if not isinstance(stop_reason, str) or not stop_reason.strip():
                raise HarnessError(
                    "ACP session/prompt did not return a stopReason"
                )
            usage = prompt_result.get("usage")
            if isinstance(usage, dict):
                session.state.usage = _json_mapping(usage)
            if supports_close:
                session.request("session/close", {"sessionId": session_id})
                session_id = None
            outcome = self._outcome(
                request,
                session.state,
                stop_reason=stop_reason,
                latency_ms=latency_ms,
            )
            return outcome
        except BaseException:
            if session is not None and session_id is not None:
                try:
                    session.notify("session/cancel", {"sessionId": session_id})
                    time.sleep(0.1)
                except HarnessError:
                    pass
            process.kill()
            raise
        finally:
            process.close()

    def _outcome(
        self,
        request: HarnessRequest,
        state: _AcpState,
        *,
        stop_reason: str,
        latency_ms: int,
    ) -> HarnessOutcome:
        grader = self._grader
        if grader is None:  # pragma: no cover - guarded in run()
            raise ExecutionError("ACP harness requires a grader")
        final_text = _truncate_utf8(
            "".join(state.final_parts), _MAX_FINAL_TEXT_BYTES
        )
        tool_calls = tuple(
            AcpToolCallSummary(name=item["name"], status=item["status"])
            for item in state.tool_calls.values()
        )
        acp_result = AcpResult(
            stop_reason=stop_reason,
            final_text=final_text,
            tool_calls=tool_calls,
            usage=state.usage,
            duration_ms=latency_ms,
        )
        verdict = grader.grade(
            GraderRequest(request=request, acp=acp_result)
        )
        cost_usd = _cost_usd(verdict, state.usage)
        trace_payload: dict[str, Any] = {
            "stop_reason": stop_reason,
            "final_text": final_text,
            "tool_calls": [
                {"name": item.name, "status": item.status}
                for item in tool_calls
            ],
            "permission_denials": state.permission_denials,
            "permission_allowances": state.permission_allowances,
            "usage": state.usage,
            "metadata": dict(request.metadata),
        }
        parts = ["acp", _trace_component(self._harness_id)]
        if self._variant is not None:
            parts.append(_trace_component(self._variant))
        parts.extend(
            (
                _trace_component(request.task_set_id),
                _trace_component(request.task_id),
            )
        )
        trace_ref = "/".join(parts)
        return HarnessOutcome(
            success=verdict.success,
            quality=verdict.quality,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
            tool_calls=len(tool_calls),
            human_interventions=0,
            regression=verdict.regression,
            safety_violation=verdict.safety_violation,
            trace_ref=trace_ref,
            trace_payload=trace_payload,
        )


def _prompt_request(
    session_id: str, request: HarnessRequest
) -> dict[str, Any]:
    blocks: list[dict[str, str]] = []
    if request.instructions:
        blocks.append({"type": "text", "text": request.instructions})
    blocks.append({"type": "text", "text": request.prompt})
    return {"sessionId": session_id, "prompt": blocks}


def _supports_session_close(initialize_result: Mapping[str, Any]) -> bool:
    capabilities = initialize_result.get("agentCapabilities")
    if not isinstance(capabilities, dict):
        return False
    session_capabilities = capabilities.get("sessionCapabilities")
    if not isinstance(session_capabilities, dict):
        return False
    close = session_capabilities.get("close")
    return isinstance(close, dict) or close is True


def _cost_usd(verdict: GraderVerdict, usage: Mapping[str, Any]) -> float:
    if verdict.cost_usd is not None:
        return float(verdict.cost_usd)
    for key in ("cost_usd", "costUsd", "cost"):
        value = usage.get(key)
        if (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and value >= 0
        ):
            return float(value)
    return 0.0
