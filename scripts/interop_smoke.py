#!/usr/bin/env python3
"""Run the credential-gated real interop smoke matrix and print a report JSON."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT / "src"):
    text = str(path)
    if text not in sys.path:
        sys.path.insert(0, text)

from tests.interop.real_smoke import (  # noqa: E402
    REAL_SMOKE_ENV,
    run_smoke_matrix,
)


def _check_report() -> dict[str, Any]:
    from tests.interop.real_smoke import (
        missing_dsh_provider_requirements,
        missing_host_mcp_requirements,
        missing_otlp_collector_requirements,
    )

    return {
        "host_mcp": missing_host_mcp_requirements(),
        "dsh_acp_provider": missing_dsh_provider_requirements(),
        "otlp_collector": missing_otlp_collector_requirements(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--check",
        action="store_true",
        help="only report missing prerequisites without running smoke",
    )
    parser.add_argument("--report", type=Path)
    args = parser.parse_args(argv)
    if args.check:
        report: dict[str, Any] = {"missing": _check_report()}
        exit_code = 0 if not any(report["missing"].values()) else 1
    else:
        os.environ.setdefault(REAL_SMOKE_ENV, "1")
        matrix = run_smoke_matrix()
        report = {
            "results": matrix["results"],
            "missing": matrix["missing"],
            "errors": {
                name: value["error"]
                for name, value in matrix["results"].items()
                if isinstance(value, dict) and "error" in value
            },
        }
        exit_code = 1 if report["errors"] else 0
    text = json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False)
    if args.report is not None:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(text + "\n", encoding="utf-8")
    print(text)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
