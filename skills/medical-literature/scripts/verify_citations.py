#!/usr/bin/env python3
"""Verify evidence-table IDs and inline [E#] citations in a report."""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

_TABLE_HEADING = re.compile(r"(?im)^##\s+evidence\s+table\s*$")
_SECTION_HEADING = re.compile(r"(?m)^##\s+")
_ROW = re.compile(r"^\|\s*(E\d+)\s*\|")
_CITATION_GROUP = re.compile(r"\[(E\d+(?:\s*,\s*E\d+)*)\]")
_PLACEHOLDERS = re.compile(r"\[(?:\?|TODO|TBD)\]|(?i:\bTBD\b)")


@dataclass(frozen=True)
class Report:
    rows: tuple[str, ...]
    citations: tuple[str, ...]
    issues: tuple[str, ...]

    @property
    def valid(self) -> bool:
        return not self.issues


def verify(text: str) -> Report:
    issues: list[str] = []
    table_rows, body_text = _split_table(text)
    if table_rows is None:
        issues.append("missing '## Evidence table' section")
        table_rows = ()
        body_text = text
    rows = [match.group(1) for line in table_rows if (match := _ROW.match(line))]
    citations: list[str] = []
    for match in _CITATION_GROUP.finditer(body_text):
        for entry in match.group(1).split(","):
            citations.append(entry.strip())
    unique_rows = sorted(set(rows), key=_id_key)
    unique_citations = sorted(set(citations), key=_id_key)
    duplicates = sorted({row for row in rows if rows.count(row) > 1}, key=_id_key)
    if duplicates:
        issues.append(f"duplicate evidence table IDs: {', '.join(duplicates)}")
    missing = [citation for citation in unique_citations if citation not in set(rows)]
    if missing:
        issues.append(f"cited IDs missing from table: {', '.join(missing)}")
    uncited = [row for row in unique_rows if row not in set(citations)]
    if uncited and unique_rows:
        issues.append(f"table IDs never cited in body: {', '.join(uncited)}")
    if _PLACEHOLDERS.search(text):
        issues.append("report contains placeholder markers")
    return Report(
        rows=tuple(unique_rows),
        citations=tuple(unique_citations),
        issues=tuple(issues),
    )


def _split_table(text: str) -> tuple[list[str] | None, str]:
    heading = _TABLE_HEADING.search(text)
    if heading is None:
        return None, text
    start = heading.end()
    next_heading = _SECTION_HEADING.search(text, start)
    end = len(text) if next_heading is None else next_heading.start()
    table_text = text[start:end]
    body_text = text[: heading.start()] + text[end:]
    return table_text.splitlines(), body_text


def _id_key(value: str) -> tuple[int, str]:
    return (int(value[1:]), value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)
    try:
        text = args.report.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    report = verify(text)
    payload = {
        "valid": report.valid,
        "rows": list(report.rows),
        "citations": list(report.citations),
        "issues": list(report.issues),
    }
    if args.as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    elif report.valid:
        print(
            f"valid: {len(report.rows)} evidence rows, "
            f"{len(report.citations)} cited IDs"
        )
    else:
        for issue in report.issues:
            print(f"error: {issue}", file=sys.stderr)
    return 0 if report.valid else 1


if __name__ == "__main__":
    raise SystemExit(main())
