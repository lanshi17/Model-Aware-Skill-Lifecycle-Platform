"""Unmarked checks for real-smoke prerequisite reporting."""

from __future__ import annotations

import pytest

from tests.interop.real_smoke import (
    REAL_SMOKE_ENV,
    missing_dsh_provider_requirements,
    missing_host_mcp_requirements,
    missing_otlp_collector_requirements,
)


def test_missing_requirements_report_gate_and_prerequisites(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(REAL_SMOKE_ENV, raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    host = missing_host_mcp_requirements()
    assert any(REAL_SMOKE_ENV in item for item in host)
    dsh = missing_dsh_provider_requirements()
    assert any(REAL_SMOKE_ENV in item for item in dsh)
    assert any("DEEPSEEK_API_KEY" in item for item in dsh)
    otlp = missing_otlp_collector_requirements()
    assert any(REAL_SMOKE_ENV in item for item in otlp)
