"""Run and measure the >=20k-case / >=1k-summary scale demonstration."""

from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from skill_lifecycle.analytics.errors import AnalyticsError
from skill_lifecycle.cli import main
from skill_lifecycle.demo.synthetic import generate_dataset


@dataclass(frozen=True)
class ScaleResult:
    root: Path
    case_records: int
    summary_runs: int
    first: dict[str, Any]
    second: dict[str, Any]
    timings_seconds: dict[str, float]
    fact_rows_after_first: int
    fact_rows_after_second: int
    summary_rows_after_first: int
    summary_rows_after_second: int
    within_ingest_limit: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "generated_at": datetime.now(UTC).isoformat(),
            "case_records": self.case_records,
            "summary_runs": self.summary_runs,
            "timings_seconds": self.timings_seconds,
            "within_ingest_limit_60s": self.within_ingest_limit,
            "fact_rows_after_first": self.fact_rows_after_first,
            "fact_rows_after_second": self.fact_rows_after_second,
            "summary_rows_after_first": self.summary_rows_after_first,
            "summary_rows_after_second": self.summary_rows_after_second,
            "first_ingest": self.first,
            "second_ingest": self.second,
        }


def run_scale_demo(
    root: Path | str,
    *,
    task_set_count: int = 60,
    cases_per_task_set: int = 20,
    bootstrap_samples: int = 10_000,
    seed: int = 42,
    ingest_limit_seconds: float = 60.0,
) -> ScaleResult:
    base = Path(root)
    base.mkdir(parents=True, exist_ok=True)
    input_dir = base / "input"
    database = base / "analysis.db"
    report_dir = base / "report"

    timings: dict[str, float] = {}
    started = time.perf_counter()
    generation = generate_dataset(
        input_dir,
        seed=20261214,
        task_set_count=task_set_count,
        cases_per_task_set=cases_per_task_set,
        include_anomalies=True,
    )
    timings["generate"] = _elapsed(started)

    started = time.perf_counter()
    first_stdout, first_stderr, first_code = _run_cli(
        [
            "ingest",
            str(input_dir),
            "--database",
            str(database),
            "--json",
        ]
    )
    timings["ingest_first"] = _elapsed(started)
    (base / "ingest-first.out.json").write_text(first_stdout, encoding="utf-8")
    if first_code != 0:
        raise AnalyticsError(f"first scale ingest failed: {first_stderr}")
    first = json.loads(first_stdout)

    fact_after_first, summary_after_first = _row_counts(database)

    started = time.perf_counter()
    second_stdout, second_stderr, second_code = _run_cli(
        [
            "ingest",
            str(input_dir),
            "--database",
            str(database),
            "--json",
        ]
    )
    timings["ingest_second"] = _elapsed(started)
    (base / "ingest-second.out.json").write_text(second_stdout, encoding="utf-8")
    if second_code != 0:
        raise AnalyticsError(f"second scale ingest failed: {second_stderr}")
    second = json.loads(second_stdout)

    fact_after_second, summary_after_second = _row_counts(database)

    started = time.perf_counter()
    report_stdout, report_stderr, report_code = _run_cli(
        [
            "report",
            str(database),
            "--output-dir",
            str(report_dir),
            "--seed",
            str(seed),
            "--bootstrap",
            str(bootstrap_samples),
        ]
    )
    timings["report"] = _elapsed(started)
    (base / "report.out.txt").write_text(report_stdout, encoding="utf-8")
    if report_code != 0:
        raise AnalyticsError(f"scale report failed: {report_stderr}")

    timings["total"] = sum(timings.values())
    result = ScaleResult(
        root=base,
        case_records=generation.case_records,
        summary_runs=generation.summary_runs,
        first=first,
        second=second,
        timings_seconds=timings,
        fact_rows_after_first=fact_after_first,
        fact_rows_after_second=fact_after_second,
        summary_rows_after_first=summary_after_first,
        summary_rows_after_second=summary_after_second,
        within_ingest_limit=timings["ingest_first"] <= ingest_limit_seconds,
    )
    (base / "timing.json").write_text(
        json.dumps(result.as_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return result


def _run_cli(argv: list[str]) -> tuple[str, str, int]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = main(argv)
    return stdout.getvalue(), stderr.getvalue(), code


def _elapsed(started: float) -> float:
    return round(time.perf_counter() - started, 6)


def _row_counts(database: Path) -> tuple[int, int]:
    connection = sqlite3.connect(database)
    try:
        facts = connection.execute("SELECT COUNT(*) FROM case_fact").fetchone()[0]
        summaries = connection.execute(
            "SELECT COUNT(*) FROM summary_run"
        ).fetchone()[0]
    finally:
        connection.close()
    return int(facts), int(summaries)
