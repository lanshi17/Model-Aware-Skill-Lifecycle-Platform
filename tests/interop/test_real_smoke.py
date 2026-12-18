"""Credential-gated real interop smoke matrix."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.interop.real_smoke import (
    missing_dsh_provider_requirements,
    missing_host_mcp_requirements,
    missing_otlp_collector_requirements,
    run_dsh_provider_smoke,
    run_host_mcp_smoke,
    run_otlp_collector_smoke,
)

pytestmark = pytest.mark.real_smoke


def _skip_if_missing(missing: list[str]) -> None:
    if missing:
        pytest.skip(
            "real smoke prerequisites missing: " + ", ".join(missing)
        )


def test_real_host_mcp_tool_call(tmp_path: Path) -> None:
    _skip_if_missing(missing_host_mcp_requirements())
    record = run_host_mcp_smoke(tmp_path / "host-smoke")
    assert record["host"] == "claude-code"
    assert record["events"] >= 2
    assert record["usage"]["calls"] >= 1
    assert record["usage"]["search_hits"] >= 1
    (tmp_path / "host-smoke-report.json").write_text(
        json.dumps(record, indent=2, sort_keys=True),
        encoding="utf-8",
    )


def test_real_dsh_acp_provider_replay(tmp_path: Path) -> None:
    _skip_if_missing(missing_dsh_provider_requirements())
    record = run_dsh_provider_smoke(tmp_path / "dsh-provider-smoke")
    assert record["host"] == "dsh-acp"
    assert record["outcome"]["success"] is True
    (tmp_path / "dsh-acp-report.json").write_text(
        json.dumps(record, indent=2, sort_keys=True),
        encoding="utf-8",
    )


def test_real_otlp_collector_post(tmp_path: Path) -> None:
    _skip_if_missing(missing_otlp_collector_requirements())
    record = run_otlp_collector_smoke(tmp_path / "otlp-smoke")
    assert record["batches"] == record["posted"] == record["received"]
    assert record["stable_ids"] is True
    (tmp_path / "otlp-report.json").write_text(
        json.dumps(record, indent=2, sort_keys=True),
        encoding="utf-8",
    )
