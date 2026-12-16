"""Errors raised by AgentOpt family integrations."""

from __future__ import annotations

from skill_registry.domain.errors import LifecycleError


class AgentOptError(LifecycleError):
    """An AgentOpt adapter is unavailable, failed, or returned invalid data."""


class UnsupportedAgentOptComponentError(AgentOptError):
    """The requested AgentOpt component is intentionally not in the main path."""
