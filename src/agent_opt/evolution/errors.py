"""Errors raised by the Evolution Orchestrator."""

from __future__ import annotations

from agent_opt.domain.errors import LifecycleError


class EvolutionError(LifecycleError):
    """An experiment or orchestration request cannot proceed."""
