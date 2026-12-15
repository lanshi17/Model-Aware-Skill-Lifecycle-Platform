"""Evaluation analytics: immutable case facts, DQ quarantine, and reports."""

from skill_lifecycle.analytics.bootstrap import bootstrap_paired_differences
from skill_lifecycle.analytics.crossmodel import build_model_comparisons
from skill_lifecycle.analytics.errors import AnalyticsError
from skill_lifecycle.analytics.ingest import ingest_directory
from skill_lifecycle.analytics.lift import build_lift_analysis
from skill_lifecycle.analytics.metrics import aggregate_facts, compare_summaries
from skill_lifecycle.analytics.report import build_analysis, write_report
from skill_lifecycle.analytics.store import SCHEMA_VERSION, AnalysisStore

__all__ = [
    "AnalysisStore",
    "AnalyticsError",
    "SCHEMA_VERSION",
    "aggregate_facts",
    "bootstrap_paired_differences",
    "build_analysis",
    "build_lift_analysis",
    "build_model_comparisons",
    "compare_summaries",
    "ingest_directory",
    "write_report",
]
