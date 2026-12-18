"""Shared fixtures for optional real-runtime interop tests."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
_MOCK_LLM = _FIXTURES / "dsh_mock_llm.py"


@dataclass(frozen=True)
class DshMockProvider:
    """Running local OpenAI-compatible mock provider for a real DSH ACP agent."""

    port: int
    request_log: Path
    workdir: Path
    patch_path: Path
    bin_path: Path
    node_path: str

    def command(self) -> tuple[str, ...]:
        return (
            self.node_path,
            str(self.bin_path),
            "--profile",
            "acp",
            "--patch",
            str(self.patch_path),
        )


def _dsh_command_parts() -> tuple[str, Path]:
    install = os.environ.get("DSH_INSTALL_DIR")
    if not install:
        pytest.skip("DSH runtime not available: DSH_INSTALL_DIR is not set")
    bin_path = Path(install) / "lib" / "bin.js"
    if not bin_path.is_file():
        pytest.skip(f"DSH runtime not available: missing {bin_path}")
    node = shutil.which("node")
    if node is None:
        pytest.skip("DSH runtime not available: node is not on PATH")
    return node, bin_path


def _wait_for_port(path: Path, timeout: float = 10.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            text = path.read_text(encoding="utf-8").strip()
            if text:
                return int(text)
        time.sleep(0.05)
    raise RuntimeError(f"mock LLM server did not publish a port at {path}")


def _write_patch(path: Path, port: int) -> None:
    path.write_text(
        "\n".join(
            (
                "- id: llm-pi-ai",
                "  name: '@deepseek-ai/dsh-llm-pi-ai'",
                "  config:",
                "    providers:",
                "      local-mock:",
                "        apiKeyEnv: MOCK_API_KEY",
                "        api: openai-completions",
                f"        baseURL: http://127.0.0.1:{port}/v1",
                "        models:",
                "          - id: mock-model",
                "            name: Mock Model",
                "            contextWindow: 8192",
                "            maxTokens: 1024",
                "- id: agent-default-model",
                "  config:",
                "    provider: local-mock",
                "    model: mock-model",
                "- id: acp",
                "  config:",
                "    provider: local-mock",
                "    model: mock-model",
                "",
            )
        ),
        encoding="utf-8",
    )


@contextmanager
def mock_provider_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[
    Callable[..., DshMockProvider]
]:
    """Factory that starts a local mock LLM and DSH ACP patch config."""
    node, bin_path = _dsh_command_parts()
    monkeypatch.setenv("MOCK_API_KEY", "sk-local-test")
    processes: list[subprocess.Popen[str]] = []
    counter = 0

    def start(
        *,
        mode: str = "text",
        tool_arguments: dict[str, Any] | None = None,
        delay_ms: int = 0,
        final_text: str = "READY",
    ) -> DshMockProvider:
        nonlocal counter
        counter += 1
        root = tmp_path / f"dsh-provider-{counter}"
        root.mkdir(parents=True)
        workdir = root / "work"
        workdir.mkdir()
        port_file = root / "port.txt"
        request_log = root / "requests.jsonl"
        args: list[str] = [
            sys.executable,
            str(_MOCK_LLM),
            "--port-file",
            str(port_file),
            "--request-log",
            str(request_log),
            "--mode",
            mode,
            "--delay-ms",
            str(delay_ms),
            "--final-text",
            final_text,
        ]
        if tool_arguments is not None:
            args += [
                "--tool-arguments",
                json.dumps(tool_arguments),
            ]
        process = subprocess.Popen(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        processes.append(process)
        port = _wait_for_port(port_file)
        patch_path = root / "acp.patch.yml"
        _write_patch(patch_path, port)
        return DshMockProvider(
            port=port,
            request_log=request_log,
            workdir=workdir,
            patch_path=patch_path,
            bin_path=bin_path,
            node_path=node,
        )

    try:
        yield start
    finally:
        for process in processes:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
