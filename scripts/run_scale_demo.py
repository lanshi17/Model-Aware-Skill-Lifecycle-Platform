#!/usr/bin/env python3
"""Run the 21,600-case / 1,080-summary scale and timing demo."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from skill_lifecycle.demo.scale import run_scale_demo


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--task-sets", type=int, default=60)
    parser.add_argument("--cases", type=int, default=20)
    parser.add_argument("--bootstrap", type=int, default=10_000)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--ingest-limit", type=float, default=60.0)
    args = parser.parse_args(argv)

    result = run_scale_demo(
        args.output,
        task_set_count=args.task_sets,
        cases_per_task_set=args.cases,
        bootstrap_samples=args.bootstrap,
        seed=args.seed,
        ingest_limit_seconds=args.ingest_limit,
    )
    print(json.dumps(result.as_dict(), indent=2, sort_keys=True))
    if not result.within_ingest_limit:
        print(f"ingest exceeded {args.ingest_limit:g} seconds", file=sys.stderr)
        return 1
    if result.second["case_records"]["accepted"] != 0:
        print("repeat ingest inserted case facts", file=sys.stderr)
        return 1
    if result.fact_rows_after_second != result.fact_rows_after_first:
        print("repeat ingest changed case_fact row count", file=sys.stderr)
        return 1
    if result.summary_rows_after_second != result.summary_rows_after_first:
        print("repeat ingest changed summary_run row count", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
