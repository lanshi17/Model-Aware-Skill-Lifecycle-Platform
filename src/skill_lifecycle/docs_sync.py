"""Refresh README usage statistics and the dashboard SVG in a skills repo."""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

from skill_lifecycle.usage import UsageReport, build_usage_report
from skill_lifecycle.visualization import write_dashboard

USAGE_START = "<!-- skill-lifecycle:usage:start -->"
USAGE_END = "<!-- skill-lifecycle:usage:end -->"
USAGE_TOP = 10
README_RELATIVE = "README.md"
SVG_RELATIVE = "assets/dashboard.svg"


@dataclass(frozen=True)
class RepoDocsReport:
    """Outcome of refreshing README usage stats and the dashboard SVG."""

    readme: str
    svg: str
    readme_changed: bool = False
    svg_changed: bool = False
    notes: tuple[str, ...] = ()


def _platform_runtime_dir() -> Path:
    override = os.environ.get("SKILL_LIFECYCLE_PLATFORM_DIR")
    if override:
        return Path(override).expanduser() / ".skill-lifecycle"
    return Path(__file__).resolve().parents[2] / ".skill-lifecycle"


def _skill_link(name: str, skills_root: Path) -> str:
    if (skills_root / name / "SKILL.md").is_file():
        return f"[`{name}`]({name}/SKILL.md)"
    return f"`{name}`"


def render_usage_section(report: UsageReport, skills_root: Path | str) -> str:
    """Render the deterministic Markdown usage block between the README markers."""
    root = Path(skills_root).expanduser()
    rows = sorted(report.skills, key=lambda item: (-item.calls, item.skill))[:USAGE_TOP]
    dates = [
        item.last_used.date().isoformat()
        for item in report.skills
        if item.last_used is not None
    ]
    as_of = max(dates) if dates else "-"
    lines = [
        "## 使用统计",
        "",
        (
            f"数据截至 **{as_of}**：总计 **{report.total_calls}** 次读取 · "
            f"**{report.distinct_skills}** 个曾被读取的技能 · "
            f"**{len(report.devices)}** 台设备 · "
            f"{report.search_queries} 次平台搜索。"
        ),
        "",
        "| 技能 | 读取次数 | 设备数 | 最近使用 |",
        "| --- | ---: | ---: | --- |",
    ]
    for item in rows:
        last_used = (
            item.last_used.date().isoformat() if item.last_used is not None else "-"
        )
        lines.append(
            f"| {_skill_link(item.skill, root)} | {item.calls} | "
            f"{len(item.devices)} | {last_used} |"
        )
    lines.extend(("", "完整动态统计以 `skill-lifecycle usage report --json` 为准。"))
    return "\n".join(lines)


def _replace_usage_block(text: str, block: str) -> str | None:
    start = text.find(USAGE_START)
    if start < 0:
        return None
    end = text.find(USAGE_END, start + len(USAGE_START))
    if end < 0:
        return None
    return (
        text[: start + len(USAGE_START)]
        + "\n"
        + block
        + "\n"
        + text[end:]
    )


def refresh_repo_docs(
    skills_root: Path | str,
    *,
    event_log: Path | str | None = None,
    shared_ledger: Path | str | None = None,
    database: Path | str | None = None,
    repo: Path | str | None = None,
) -> RepoDocsReport:
    """Regenerate the marked README usage block and the dashboard SVG."""
    root = Path(skills_root).expanduser()
    event_log_path = (
        None if event_log is None else Path(event_log).expanduser()
    )
    shared_ledger_path = (
        None if shared_ledger is None else Path(shared_ledger).expanduser()
    )
    readme = root / README_RELATIVE
    svg = root / SVG_RELATIVE
    if not readme.is_file():
        return RepoDocsReport(
            str(readme),
            str(svg),
            notes=("README.md is missing; skipped doc refresh",),
        )
    original = readme.read_text(encoding="utf-8")
    report = build_usage_report(
        skills_root=root,
        event_log=event_log_path,
        shared_ledger=shared_ledger_path,
    )
    updated = _replace_usage_block(original, render_usage_section(report, root))
    if updated is None:
        return RepoDocsReport(
            str(readme),
            str(svg),
            notes=(
                "README.md usage markers are missing; skipped doc refresh",
            ),
        )
    readme_changed = updated != original
    if readme_changed:
        readme.write_text(updated, encoding="utf-8")
    runtime = _platform_runtime_dir()
    database_path = (
        Path(database).expanduser() if database is not None else runtime / "registry.db"
    )
    repo_path = (
        Path(repo).expanduser() if repo is not None else runtime / "repo"
    )
    with tempfile.TemporaryDirectory() as temp_dir:
        candidate = Path(temp_dir) / "dashboard.svg"
        write_dashboard(
            output=candidate,
            skills_root=root,
            database=database_path,
            repo=repo_path,
            event_log=event_log_path,
            shared_ledger=shared_ledger_path,
            output_format="svg",
        )
        rendered = candidate.read_bytes()
    previous = svg.read_bytes() if svg.is_file() else None
    svg_changed = rendered != previous
    if svg_changed:
        svg.parent.mkdir(parents=True, exist_ok=True)
        svg.write_bytes(rendered)
    return RepoDocsReport(
        str(readme),
        str(svg),
        readme_changed=readme_changed,
        svg_changed=svg_changed,
    )
