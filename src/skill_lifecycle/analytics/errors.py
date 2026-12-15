"""Errors raised by evaluation ingestion and report generation."""

from __future__ import annotations

from skill_lifecycle.domain.errors import LifecycleError


class AnalyticsError(LifecycleError):
    """Evaluation analytics inputs or options are invalid."""
