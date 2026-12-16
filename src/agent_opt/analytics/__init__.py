"""Evaluation analytics: immutable case facts, DQ quarantine, and reports."""

from agent_opt.analytics.bootstrap import bootstrap_paired_differences
from agent_opt.analytics.crossmodel import build_model_comparisons
from agent_opt.analytics.errors import AnalyticsError
from agent_opt.analytics.ingest import ingest_directory
from agent_opt.analytics.lift import build_lift_analysis
from agent_opt.analytics.metrics import aggregate_facts, compare_summaries
from agent_opt.analytics.report import build_analysis, write_report
from agent_opt.analytics.store import SCHEMA_VERSION, AnalysisStore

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
