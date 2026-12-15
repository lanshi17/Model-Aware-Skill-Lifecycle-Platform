"""Scale and repeat-ingest regression for 21,600 cases and 1,080 summaries."""

from __future__ import annotations

from pathlib import Path

from skill_lifecycle.analytics.store import AnalysisStore
from skill_lifecycle.demo.scale import run_scale_demo


def test_twenty_thousand_case_scale_ingests_within_limit_and_is_idempotent(
    tmp_path: Path,
) -> None:
    result = run_scale_demo(
        tmp_path / "scale",
        task_set_count=60,
        cases_per_task_set=20,
        bootstrap_samples=20,
    )

    assert result.case_records == 21_600
    assert result.summary_runs == 1_080
    assert result.first["case_records"]["accepted"] == 21_600
    assert result.first["case_records"]["conserved"] is True
    assert result.first["summary_runs"]["total"] >= 1_000
    assert result.within_ingest_limit, result.timings_seconds

    assert result.second["case_records"]["accepted"] == 0
    assert result.second["summary_runs"]["accepted"] == 0
    assert result.fact_rows_after_first == result.fact_rows_after_second == 21_600
    assert result.summary_rows_after_first == result.summary_rows_after_second
    assert result.summary_rows_after_first >= 1_000

    with AnalysisStore(tmp_path / "scale" / "analysis.db") as store:
        assert store.schema_version == 2
        assert len(store.all_facts()) == 21_600


def test_scale_ingest_limit_failure_is_explicit(tmp_path: Path) -> None:
    result = run_scale_demo(
        tmp_path / "small-scale",
        task_set_count=1,
        cases_per_task_set=1,
        bootstrap_samples=1,
        ingest_limit_seconds=0.0,
    )

    assert result.case_records == 18
    assert result.first["case_records"]["accepted"] == 18
    assert result.within_ingest_limit is False
    assert result.second["case_records"]["accepted"] == 0
