"""BM25 skill routing and search event tests."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from skill_lifecycle.cli import main
from skill_lifecycle.events import EventKind, EventLedger
from skill_lifecycle.routing import VisibilityMode, search_skills
from skill_lifecycle.usage import SkillUsageStats


def _write_skill(
    root: Path,
    name: str,
    description: str,
    *,
    hidden: bool = False,
) -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    hidden_line = "hide: true\n" if hidden else ""
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        f"{hidden_line}"
        f"name: {name}\n"
        f"description: {description}\n"
        "---\n"
        "Instructions.\n",
        encoding="utf-8",
    )
    return skill_dir


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "skills"
    _write_skill(
        root,
        "data-analysis",
        "Analyze tabular data with pandas, statistics, and visualization.",
    )
    _write_skill(
        root,
        "pdf-tools",
        "Extract text from PDF documents and tables.",
    )
    _write_skill(
        root,
        "benchling-lim",
        "Hidden benchling LIMS and lab sample integration.",
        hidden=True,
    )
    _write_skill(
        root,
        "scanpy-cluster",
        "Analyze single cell RNA sequencing with clustering.",
    )
    _write_skill(root, "unused-private", "Private helper.", hidden=True)
    _write_skill(root, "skill-router", "Router implementation.")
    return root


def test_bm25_ranks_name_and_description_hits(tmp_path: Path) -> None:
    root = _root(tmp_path)

    hits = search_skills(root, "pandas visualization")
    assert hits
    assert hits[0].name == "data-analysis"

    pdf_hits = search_skills(root, "pdf extract table")
    assert pdf_hits
    assert pdf_hits[0].name == "pdf-tools"
    assert pdf_hits[0].hidden is False


def test_visibility_modes_filter_hidden_skills(tmp_path: Path) -> None:
    root = _root(tmp_path)

    all_hits = search_skills(root, "benchling LIMS")
    assert [hit.name for hit in all_hits] == ["benchling-lim"]
    assert all_hits[0].hidden is True

    assert search_skills(root, "benchling", mode=VisibilityMode.VISIBLE) == ()
    hidden_hits = search_skills(root, "benchling", mode=VisibilityMode.HIDDEN)
    assert [hit.name for hit in hidden_hits] == ["benchling-lim"]


def test_cjk_queries_expand_through_zh_map(tmp_path: Path) -> None:
    root = _root(tmp_path)

    hits = search_skills(root, "单细胞 聚类")

    assert hits
    assert hits[0].name == "scanpy-cluster"


def test_empty_query_missing_root_and_zero_top(tmp_path: Path) -> None:
    root = _root(tmp_path)

    assert search_skills(root, "!!!") == ()
    assert search_skills(tmp_path / "missing", "pandas") == ()
    assert search_skills(root, "pandas", top=0) == ()
    assert search_skills(root, "pandas", top=1)[0].name == "data-analysis"


def test_search_cli_json_and_event_recording(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _root(tmp_path)
    ledger_path = Path(os.environ["SKILL_LIFECYCLE_EVENTS"])

    assert (
        main(
            [
                "search",
                "clinical",
                "literature",
                "--skills-root",
                str(root),
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == []
    assert (
        main(
            [
                "search",
                "clinical",
                "literature",
                "--skills-root",
                str(root),
                "--no-event",
            ]
        )
        == 1
    )
    assert "no match for:" in capsys.readouterr().out
    events = EventLedger(ledger_path).read(event=EventKind.SKILL_SEARCH)
    assert len(events) == 1
    assert events[0].data["query"] == "clinical literature"

    assert (
        main(
            [
                "search",
                "pandas",
                "--skills-root",
                str(root),
                "--top",
                "3",
                "--json",
            ]
        )
        == 0
    )
    payload: Any = json.loads(capsys.readouterr().out)
    assert isinstance(payload, list) and payload
    assert payload[0]["name"] == "data-analysis"
    assert payload[0]["hidden"] is False
    assert set(payload[0]) == {
        "score",
        "name",
        "hidden",
        "description",
        "usage_score",
        "calls",
        "search_bias",
    }

    events = EventLedger(ledger_path).read(event=EventKind.SKILL_SEARCH)
    assert len(events) == 2
    hits = events[-1].data["hits"]
    assert isinstance(hits, list) and hits
    assert hits[0]["name"] == "data-analysis"
    assert hits[0]["rank"] == 1
    assert events[-1].data["mode"] == "all"

    assert (
        main(
            [
                "search",
                "benchling",
                "--skills-root",
                str(root),
                "--visible",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == []
    events = EventLedger(ledger_path).read(event=EventKind.SKILL_SEARCH)
    assert events[-1].data["mode"] == "visible"

    assert (
        main(
            [
                "search",
                "pandas",
                "--skills-root",
                str(root),
                "--no-event",
                "--json",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert len(EventLedger(ledger_path).read(event=EventKind.SKILL_SEARCH)) == 3


def test_usage_aware_ranking_boosts_used_skill(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    _write_skill(root, "alpha-helper", "Helper skill for testing.")
    _write_skill(root, "beta-helper", "Helper skill for testing.")

    baseline = search_skills(root, "helper")
    assert [hit.name for hit in baseline] == ["alpha-helper", "beta-helper"]

    usage = {
        "alpha-helper": SkillUsageStats(
            skill="alpha-helper",
            calls=1,
            usage_score=1.0,
            search_bias=0.0,
        ),
        "beta-helper": SkillUsageStats(
            skill="beta-helper",
            calls=12,
            usage_score=3.0,
            search_bias=0.5,
        ),
    }
    hits = search_skills(root, "helper", usage=usage, usage_weight=1.0)
    assert [hit.name for hit in hits] == ["beta-helper", "alpha-helper"]
    assert hits[0].usage_score == 3.0
    assert hits[0].calls == 12
    assert hits[0].search_bias == 0.5
    assert hits[1].calls == 1
    assert search_skills(root, "helper", usage=usage, usage_weight=0.0)[0].name == (
        "alpha-helper"
    )
    with pytest.raises(ValueError):
        search_skills(root, "helper", usage=usage, usage_weight=-1)


def test_search_cli_usage_aware_reads_event_ledger(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "skills"
    _write_skill(root, "alpha-helper", "Helper skill for testing.")
    _write_skill(root, "beta-helper", "Helper skill for testing.")
    ledger = EventLedger(Path(os.environ["SKILL_LIFECYCLE_EVENTS"]))
    base = datetime(2026, 1, 1, tzinfo=UTC)
    for index in range(3):
        ledger.append_event(
            EventKind.SKILL_READ,
            skill="beta-helper",
            device="dev-a",
            ts=base + timedelta(minutes=index),
            data={},
        )

    assert (
        main(
            [
                "search",
                "helper",
                "--skills-root",
                str(root),
                "--usage-aware",
                "--usage-weight",
                "1.0",
                "--no-event",
                "--json",
            ]
        )
        == 0
    )
    payload: Any = json.loads(capsys.readouterr().out)
    assert [item["name"] for item in payload] == ["beta-helper", "alpha-helper"]
    assert payload[0]["calls"] == 3
    assert payload[0]["usage_score"] > 0
    assert payload[0]["search_bias"] == 0.0

    assert (
        main(
            [
                "search",
                "helper",
                "--skills-root",
                str(root),
                "--usage-weight",
                "-1",
                "--no-event",
                "--json",
            ]
        )
        == 1
    )
    assert "--usage-weight must be non-negative" in capsys.readouterr().err
