"""Merged usage accounting and search-bias signals."""

from __future__ import annotations

import json
import math
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from skill_lifecycle.cli import main
from skill_lifecycle.events import EventKind, EventLedger
from skill_lifecycle.usage import build_usage_report


def _write_skill(root: Path, name: str) -> None:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        f"name: {name}\n"
        f"description: {name} skill.\n"
        "---\n"
        "Instructions.\n",
        encoding="utf-8",
    )


def _line(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload) + "\n")


def _seed_sources(root: Path, platform_ledger: Path) -> datetime:
    _write_skill(root, "alpha")
    _write_skill(root, "beta")
    _write_skill(root, "gamma")
    _write_skill(root, "unused")
    base = datetime(2026, 1, 1, tzinfo=UTC)
    ledger = EventLedger(platform_ledger)
    ledger.append_event(
        EventKind.SKILL_READ,
        skill="alpha",
        device="dev-a",
        ts=base,
        data={},
    )
    ledger.append_event(
        EventKind.SKILL_SEARCH,
        skill=None,
        device="dev-a",
        ts=base + timedelta(minutes=1),
        detail="alpha beta",
        data={
            "query": "alpha beta",
            "mode": "all",
            "top": 5,
            "hits": [
                {"name": "alpha", "score": 2.0, "rank": 1, "hidden": False},
                {"name": "beta", "score": 1.0, "rank": 2, "hidden": False},
            ],
        },
    )
    ledger.append_event(
        EventKind.SKILL_READ,
        skill="alpha",
        device="dev-a",
        ts=base + timedelta(minutes=2),
        data={},
    )
    ledger.append_event(
        EventKind.SKILL_READ,
        skill="beta",
        device="dev-a",
        ts=base + timedelta(minutes=3),
        data={},
    )
    _line(
        root / ".skill-usage.jsonl",
        {
            "ts": (base + timedelta(minutes=10)).isoformat(),
            "skill": "gamma",
            "source": "read",
            "device": "dev-x",
        },
    )
    _line(
        root / "skill-usage" / "usage" / "dev-x.jsonl",
        {
            "ts": (base + timedelta(minutes=10)).isoformat(),
            "skill": "gamma",
            "source": "read",
            "device": "dev-x",
        },
    )
    _line(
        root / "skill-usage" / "usage" / "dev-x.jsonl",
        {
            "ts": (base + timedelta(minutes=20)).isoformat(),
            "skill": "beta",
            "source": "read",
            "device": "dev-x",
        },
    )
    _line(
        root / ".skill-usage-remote" / "usage" / "dev-y.jsonl",
        {
            "ts": (base + timedelta(minutes=25)).isoformat(),
            "skill": "alpha",
            "source": "read",
            "device": "dev-y",
        },
    )
    return base


def test_usage_report_merges_ledgers_shards_and_computes_search_bias(
    tmp_path: Path,
) -> None:
    root = tmp_path / "skills"
    platform_ledger = Path(os.environ["SKILL_LIFECYCLE_EVENTS"])
    _seed_sources(root, platform_ledger)

    report = build_usage_report(skills_root=root)

    assert report.total_calls == 6
    assert report.distinct_skills == 3
    assert report.search_queries == 1
    assert report.search_assisted_reads == 2
    assert report.search_bias == pytest.approx(2 / 6)
    assert report.devices == ("dev-a", "dev-x", "dev-y")
    assert report.missing_skills == ("unused",)
    by_name = {item.skill: item for item in report.skills}
    alpha = by_name["alpha"]
    assert alpha.calls == 3
    assert alpha.direct_reads == 2
    assert alpha.search_assisted_reads == 1
    assert alpha.search_bias == pytest.approx(1 / 3)
    assert alpha.search_hits == 1
    assert alpha.search_top_hits == 1
    assert alpha.search_priority == 1.0
    assert alpha.usage_score == pytest.approx(
        math.log1p(3) + 0.5 * math.log1p(1.0), abs=1e-6
    )
    assert alpha.last_used == datetime(2026, 1, 1, 0, 25, tzinfo=UTC)
    beta = by_name["beta"]
    assert beta.calls == 2
    assert beta.search_assisted_reads == 1
    assert beta.search_bias == 0.5
    assert beta.search_hits == 1
    assert beta.search_top_hits == 0
    assert beta.search_priority == 0.5
    gamma = by_name["gamma"]
    assert gamma.calls == 1
    assert gamma.search_bias == 0.0
    assert gamma.search_hits == 0
    assert gamma.usage_score == pytest.approx(math.log1p(1), abs=1e-6)


def test_usage_report_local_only_and_backfill(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    platform_ledger = Path(os.environ["SKILL_LIFECYCLE_EVENTS"])
    base = _seed_sources(root, platform_ledger)

    local = build_usage_report(skills_root=root, local_only=True)
    assert local.total_calls == 4
    assert "dev-y" not in local.devices
    assert local.devices == ("dev-a", "dev-x")

    sessions = tmp_path / "sessions" / "session-1"
    sessions.mkdir(parents=True)
    _line(
        sessions / "transcript.jsonl",
        {
            "timestamp": (base + timedelta(minutes=30)).isoformat(),
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "text",
                        "text": "[Skill file: /tmp/skills/alpha/SKILL.md]\n",
                    }
                ],
            },
        },
    )
    backfilled = build_usage_report(
        skills_root=root,
        backfill=True,
        sessions_dir=tmp_path / "sessions",
    )
    alpha = next(item for item in backfilled.skills if item.skill == "alpha")
    assert alpha.calls == 4
    assert backfilled.backfill is True


def test_usage_cli_json_human_and_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "skills"
    platform_ledger = Path(os.environ["SKILL_LIFECYCLE_EVENTS"])
    _seed_sources(root, platform_ledger)

    assert (
        main(["usage", "report", "--skills-root", str(root), "--json"]) == 0
    )
    payload: Any = json.loads(capsys.readouterr().out)
    assert payload["total_calls"] == 6
    assert payload["search_bias"] == pytest.approx(2 / 6)
    assert payload["missing_skills"] == ["unused"]
    assert {item["skill"] for item in payload["skills"]} == {
        "alpha",
        "beta",
        "gamma",
    }
    assert all(item["usage_score"] > 0 for item in payload["skills"])

    assert (
        main(
            [
                "usage",
                "report",
                "--skills-root",
                str(root),
                "--sort",
                "search_bias",
                "--json",
            ]
        )
        == 0
    )
    by_bias: Any = json.loads(capsys.readouterr().out)
    assert [item["skill"] for item in by_bias["skills"]] == [
        "beta",
        "alpha",
        "gamma",
    ]

    assert (
        main(
            [
                "usage",
                "report",
                "--skills-root",
                str(root),
                "--sort",
                "usage_score",
                "--json",
            ]
        )
        == 0
    )
    by_score: Any = json.loads(capsys.readouterr().out)
    assert by_score["skills"][0]["skill"] == "alpha"
    assert [item["skill"] for item in by_score["skills"]] == [
        "alpha",
        "beta",
        "gamma",
    ]

    assert (
        main(
            [
                "usage",
                "report",
                "--skills-root",
                str(root),
                "--local-only",
                "--json",
            ]
        )
        == 0
    )
    local_payload: Any = json.loads(capsys.readouterr().out)
    assert local_payload["total_calls"] == 4

    assert (
        main(
            [
                "usage",
                "report",
                "--skills-root",
                str(root),
                "--missing",
            ]
        )
        == 0
    )
    human = capsys.readouterr().out
    assert "calls=6" in human
    assert "search_queries=1" in human
    assert "never used (1):" in human
    assert "unused" in human

    monkeypatch.setenv("SKILL_USAGE_SESSIONS", str(tmp_path / "missing"))
    assert (
        main(
            [
                "usage",
                "report",
                "--skills-root",
                str(root),
                "--since",
                "bad",
            ]
        )
        == 1
    )
    assert "invalid --since" in capsys.readouterr().err
