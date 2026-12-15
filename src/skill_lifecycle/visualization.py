"""Self-contained composite statistics dashboard for the skill library."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html import escape
from pathlib import Path

from skill_lifecycle.agents import AgentRootReport, plan_agent_roots
from skill_lifecycle.audit import AuditReport, build_audit_report
from skill_lifecycle.discovery import DiscoveredSkill, DiscoveryReport, discover_skills
from skill_lifecycle.events import EventKind, read_ledger_events, resolve_event_log
from skill_lifecycle.usage import UsageReport, build_usage_report

_PANEL_WIDTH = 572
_PANEL_HEIGHT = 224
_PANEL_GAP = 16
_CONTENT_WIDTH = _PANEL_WIDTH - 32
_CONTENT_HEIGHT = _PANEL_HEIGHT - 42


@dataclass(frozen=True)
class ReadActivity:
    """One day of skill read counts."""

    day: str
    reads: int


@dataclass(frozen=True)
class DashboardData:
    """Collected statistics and findings used to render the dashboard."""

    generated_at: datetime
    skills_root: str
    database: str
    usage: UsageReport
    discovery: DiscoveryReport
    audit: AuditReport
    agent_roots: tuple[AgentRootReport, ...]
    read_activity: tuple[ReadActivity, ...]


@dataclass(frozen=True)
class VisualizationResult:
    """Summary returned after writing a dashboard file."""

    output: str
    generated_at: str
    status: str
    managed: int
    released: int
    reads: int
    devices: int
    audit_errors: int
    audit_warnings: int


def _read_activity(
    *,
    skills_root: Path,
    event_log: Path | None,
    shared_ledger: Path | None = None,
    days: int = 14,
) -> tuple[ReadActivity, ...]:
    log_path = resolve_event_log(event_log, skills_root=skills_root)
    events = read_ledger_events(
        log_path,
        shared_ledger,
        skills_root=skills_root,
        event=EventKind.SKILL_READ,
    )
    if not events:
        return ()
    counts = Counter(event.ts.date() for event in events)
    end = max(counts)
    start = end - timedelta(days=days - 1)
    return tuple(
        ReadActivity(
            day=(start + timedelta(days=offset)).isoformat(),
            reads=counts.get(start + timedelta(days=offset), 0),
        )
        for offset in range(days)
    )


def build_dashboard_data(
    *,
    skills_root: Path | str,
    database: Path | str,
    repo: Path | str,
    event_log: Path | None = None,
    shared_ledger: Path | None = None,
) -> DashboardData:
    """Collect usage, discovery, audit, and agent-link statistics."""
    root = Path(skills_root).expanduser().resolve()
    database_path = Path(database).expanduser()
    usage = build_usage_report(
        skills_root=root,
        event_log=event_log,
        shared_ledger=shared_ledger,
    )
    discovery = discover_skills(
        skills_root=root,
        database=database_path,
    )
    audit = build_audit_report(
        skills_root=root,
        database=database_path,
        repo=repo,
        event_log=event_log,
    )
    agents = plan_agent_roots(
        skills_root=root,
        database=database_path,
    )
    return DashboardData(
        generated_at=datetime.now(UTC),
        skills_root=str(root),
        database=str(database_path),
        usage=usage,
        discovery=discovery,
        audit=audit,
        agent_roots=agents.roots,
        read_activity=_read_activity(
            skills_root=root,
            event_log=event_log,
            shared_ledger=shared_ledger,
        ),
    )


def _central_skills(report: DiscoveryReport) -> list[DiscoveredSkill]:
    return [
        skill
        for skill in report.skills
        if skill.location == "central" and skill.kind == "managed"
    ]


def _management_counts(report: DiscoveryReport) -> dict[str, int]:
    return dict(
        sorted(
            Counter(
                skill.management
                for skill in _central_skills(report)
            ).items()
        )
    )


def _inventory_segments(
    report: DiscoveryReport,
) -> tuple[tuple[str, int, str], ...]:
    counts = _management_counts(report)
    return (
        ("released", counts.get("released", 0), "var(--success)"),
        ("pending", counts.get("pending", 0), "var(--warning)"),
        ("unreleased", counts.get("unreleased", 0), "var(--muted)"),
        ("retired", counts.get("retired", 0), "var(--error)"),
        ("unregistered", counts.get("unregistered", 0), "var(--accent)"),
    )


def _svg_text(
    x: float,
    y: float,
    text: str,
    *,
    anchor: str = "start",
    css_class: str = "panel-label",
) -> str:
    return (
        f'<text x="{x:.1f}" y="{y:.1f}" text-anchor="{anchor}" '
        f'class="{css_class}">{escape(text)}</text>'
    )


def _empty_svg(text: str) -> str:
    return f'<text x="0" y="22" class="muted-svg">{escape(text)}</text>'


def _panel(
    x: int,
    y: int,
    title: str,
    body: str,
) -> str:
    return (
        f'<g transform="translate({x} {y})">'
        f'<rect width="{_PANEL_WIDTH}" height="{_PANEL_HEIGHT}" '
        f'rx="14" class="panel"/>'
        f'<text x="16" y="25" class="panel-title">{escape(title)}</text>'
        f'<g transform="translate(16 42)">{body}</g></g>'
    )


def _top_skills_body(data: DashboardData) -> str:
    skills = data.usage.skills[:8]
    if not skills:
        return _empty_svg("No usage data yet.")
    row_height = min(20.0, _CONTENT_HEIGHT / len(skills))
    maximum = max(item.calls for item in skills) or 1
    label_width = 158
    bar_width = _CONTENT_WIDTH - label_width - 40
    parts: list[str] = []
    for index, item in enumerate(skills):
        y = row_height * index + 13
        width = bar_width * item.calls / maximum
        bias = "-" if item.search_bias is None else f"{item.search_bias:.2f}"
        tooltip = (
            f"{item.skill}: {item.calls} reads, {len(item.devices)} devices, "
            f"usage {item.usage_score:.2f}, bias {bias}"
        )
        parts.extend(
            (
                _svg_text(0, y, f"{index + 1}. {item.skill}"),
                (
                    f'<rect x="{label_width}" y="{y - 10}" width="{width:.1f}" '
                    f'height="12" rx="4" class="primary-bar">'
                    f"<title>{escape(tooltip)}</title></rect>"
                ),
                _svg_text(
                    label_width + width + 6,
                    y,
                    str(item.calls),
                    css_class="panel-value",
                ),
            )
        )
    return "".join(parts)


def _activity_body(data: DashboardData) -> str:
    activity = data.read_activity
    if not activity:
        return _empty_svg("No read activity recorded.")
    maximum = max(item.reads for item in activity) or 1
    left = 34
    bottom = _CONTENT_HEIGHT - 22
    chart_width = _CONTENT_WIDTH - left - 8
    chart_height = bottom - 22
    step = chart_width / len(activity)
    width = max(7.0, step * 0.56)
    parts = [
        (
            f'<line x1="{left}" y1="{bottom}" x2="{_CONTENT_WIDTH - 8}" '
            f'y2="{bottom}" class="axis"/>'
        )
    ]
    for index, item in enumerate(activity):
        x = left + index * step + (step - width) / 2
        height = chart_height * item.reads / maximum
        y = bottom - height
        parts.extend(
            (
                (
                    f'<rect x="{x:.1f}" y="{y:.1f}" width="{width:.1f}" '
                    f'height="{height:.1f}" rx="3" class="primary-bar">'
                    f"<title>{escape(item.day)}: {item.reads} reads</title></rect>"
                ),
                _svg_text(
                    x + width / 2,
                    y - 5,
                    str(item.reads),
                    anchor="middle",
                    css_class="panel-value",
                ),
                _svg_text(
                    x + width / 2,
                    bottom + 16,
                    item.day[5:],
                    anchor="middle",
                    css_class="panel-tick",
                ),
            )
        )
    return "".join(parts)


def _search_body(data: DashboardData) -> str:
    skills = data.usage.skills[:8]
    if not skills:
        return _empty_svg("No usage signals yet.")
    max_score = max(item.usage_score for item in skills) or 1
    max_priority = max(item.search_priority for item in skills) or 1
    label_width = 146
    bar_width = _CONTENT_WIDTH - label_width - 42
    row_height = min(20.0, _CONTENT_HEIGHT / len(skills))
    parts: list[str] = []
    for index, item in enumerate(skills):
        y = row_height * index + 12
        score_width = bar_width * item.usage_score / max_score
        priority_width = bar_width * item.search_priority / max_priority
        tooltip = (
            f"{item.skill}: score {item.usage_score:.3f}, "
            f"priority {item.search_priority:.3f}, "
            f"search hits {item.search_hits}"
        )
        parts.extend(
            (
                _svg_text(0, y, item.skill),
                (
                    f'<rect x="{label_width}" y="{y - 11}" '
                    f'width="{score_width:.1f}" height="7" rx="3" '
                    f'class="primary-bar"><title>{escape(tooltip)}</title></rect>'
                ),
                (
                    f'<rect x="{label_width}" y="{y - 1}" '
                    f'width="{priority_width:.1f}" height="4" rx="2" '
                    f'class="priority-bar"><title>{escape(tooltip)}</title></rect>'
                ),
                _svg_text(
                    label_width + score_width + 5,
                    y,
                    f"{item.usage_score:.2f}",
                    css_class="panel-value",
                ),
            )
        )
    return "".join(parts)


def _agent_body(data: DashboardData) -> str:
    if not data.agent_roots:
        return _empty_svg("No agent roots detected.")
    parts: list[str] = []
    row_height = min(78, _CONTENT_HEIGHT / len(data.agent_roots))
    for index, report in enumerate(data.agent_roots):
        y = index * row_height
        segments = (
            ("linked", len(report.linked), "var(--success)"),
            ("missing", len(report.missing), "var(--warning)"),
            ("stale", len(report.stale), "var(--error)"),
            ("conflicts", len(report.conflicts), "var(--error)"),
            ("unmanaged", len(report.unmanaged), "var(--muted)"),
        )
        total = sum(value for _, value, _ in segments) or 1
        parts.append(_svg_text(0, y + 12, report.name))
        parts.append(
            _svg_text(
                _CONTENT_WIDTH,
                y + 12,
                f"{len(report.linked)} linked",
                anchor="end",
                css_class="panel-value",
            )
        )
        x = 0.0
        for label, value, color in segments:
            if value <= 0:
                continue
            width = _CONTENT_WIDTH * value / total
            parts.append(
                f'<rect x="{x:.1f}" y="{y + 20}" width="{width:.1f}" '
                f'height="15" rx="3" fill="{color}">'
                f"<title>{escape(label)}: {value}</title></rect>"
            )
            if width > 42:
                parts.append(
                    _svg_text(
                        x + width / 2,
                        y + 31,
                        str(value),
                        anchor="middle",
                        css_class="segment-text",
                    )
                )
            x += width
        parts.append(
            _svg_text(
                0,
                y + 49,
                f"missing {len(report.missing)} · stale {len(report.stale)} · "
                f"conflicts {len(report.conflicts)} · unmanaged "
                f"{len(report.unmanaged)}",
                css_class="panel-tick",
            )
        )
    return "".join(parts)


def _management_body(data: DashboardData) -> str:
    segments = _inventory_segments(data.discovery)
    total = sum(value for _, value, _ in segments) or 1
    parts = [
        _svg_text(
            0,
            10,
            f"{total} central skill records",
            css_class="panel-tick",
        )
    ]
    x = 0.0
    for label, value, color in segments:
        if value <= 0:
            continue
        width = _CONTENT_WIDTH * value / total
        parts.append(
            f'<rect x="{x:.1f}" y="22" width="{width:.1f}" height="28" '
            f'rx="4" fill="{color}"><title>{escape(label)}: {value}</title></rect>'
        )
        if width > 42:
            parts.append(
                _svg_text(
                    x + width / 2,
                    41,
                    str(value),
                    anchor="middle",
                    css_class="segment-text",
                )
            )
        x += width
    legend_x = 0
    legend_y = 70
    for index, (label, value, color) in enumerate(segments):
        if value <= 0:
            continue
        if index >= 3:
            legend_y = 94
            legend_x = 0
        parts.append(
            f'<rect x="{legend_x}" y="{legend_y - 9}" width="9" height="9" '
            f'rx="2" fill="{color}"/>'
        )
        parts.append(
            _svg_text(
                legend_x + 14,
                legend_y,
                f"{label} {value}",
                css_class="panel-tick",
            )
        )
        legend_x += 175
    return "".join(parts)


def _discovery_body(data: DashboardData) -> str:
    rows = tuple(
        item
        for item in (
            ("managed", data.discovery.counts.get("managed", 0), "var(--accent)"),
            ("linked", data.discovery.counts.get("linked", 0), "var(--success)"),
            ("unmanaged", data.discovery.counts.get("unmanaged", 0), "var(--warning)"),
            (
                "broken",
                data.discovery.counts.get("broken_link", 0),
                "var(--error)",
            ),
            (
                "external",
                data.discovery.counts.get("external", 0),
                "var(--muted)",
            ),
        )
        if item[1] > 0
    )
    if not rows:
        return _empty_svg("No skills discovered.")
    maximum = max(value for _, value, _ in rows) or 1
    parts: list[str] = []
    for index, (label, value, color) in enumerate(rows):
        y = index * 20 + 12
        width = 380 * value / maximum
        parts.extend(
            (
                _svg_text(0, y, label, css_class="panel-tick"),
                (
                    f'<rect x="86" y="{y - 9}" width="{width:.1f}" '
                    f'height="12" rx="3" fill="{color}"/>'
                ),
                _svg_text(86 + width + 6, y, str(value), css_class="panel-value"),
            )
        )
    audit_color = "var(--error)" if data.audit.errors else "var(--warning)"
    if data.audit.status == "pass":
        audit_color = "var(--success)"
    parts.append(
        _svg_text(
            0,
            _CONTENT_HEIGHT - 6,
            f"audit {data.audit.status} · {data.audit.errors} errors · "
            f"{data.audit.warnings} warnings",
            css_class="panel-tick",
        )
    )
    parts.append(
        f'<circle cx="{_CONTENT_WIDTH - 16}" cy="{_CONTENT_HEIGHT - 10}" '
        f'r="6" fill="{audit_color}"/>'
    )
    return "".join(parts)


def _composite_panels(data: DashboardData) -> str:
    x1 = 20
    x2 = x1 + _PANEL_WIDTH + _PANEL_GAP
    y1 = 20
    y2 = y1 + _PANEL_HEIGHT + _PANEL_GAP
    y3 = y2 + _PANEL_HEIGHT + _PANEL_GAP
    return "".join(
        (
            _panel(x1, y1, "Top skills by reads", _top_skills_body(data)),
            _panel(x2, y1, "Read activity · 14 days", _activity_body(data)),
            _panel(x1, y2, "Usage score & search priority", _search_body(data)),
            _panel(x2, y2, "Agent roots", _agent_body(data)),
            _panel(x1, y3, "Management state", _management_body(data)),
            _panel(x2, y3, "Discovery & audit", _discovery_body(data)),
        )
    )


def _composite_svg(data: DashboardData) -> str:
    return (
        '<svg class="composite" viewBox="0 0 1200 760" '
        'role="img" aria-label="Skill library statistics composite">'
        + _composite_panels(data)
        + "</svg>"
    )


_STANDALONE_SVG_STYLE = """
svg {
  --bg: #f5f7fb;
  --panel: #ffffff;
  --panel-2: #eef2fb;
  --text: #17203a;
  --muted: #60708f;
  --border: #d8e0f0;
  --accent: #3b5bdb;
  --success: #15803d;
  --warning: #b45309;
  --error: #b91c1c;
  font-family: Inter, ui-sans-serif, system-ui, -apple-system, sans-serif;
}
.panel { fill: var(--panel-2); stroke: var(--border); stroke-width: 1; }
.panel-title { fill: var(--text); font-size: 12px; font-weight: 700; }
.panel-label { fill: var(--text); font-size: 10.5px; }
.panel-value { fill: var(--muted); font-size: 10px; }
.panel-tick { fill: var(--muted); font-size: 9px; }
.muted-svg { fill: var(--muted); font-size: 11px; }
.segment-text { fill: #081021; font-size: 10px; font-weight: 700; }
.primary-bar { fill: var(--accent); opacity: .9; }
.priority-bar { fill: var(--warning); opacity: .85; }
.axis { stroke: var(--border); stroke-width: 1; }
"""


def _standalone_svg(data: DashboardData) -> str:
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 760" '
        'width="1200" height="760" role="img" '
        'aria-label="Skill library statistics composite">'
        f"<style>{_STANDALONE_SVG_STYLE}</style>"
        f'<rect width="1200" height="760" rx="18" fill="var(--bg)"/>'
        + _composite_panels(data)
        + "</svg>"
    )


def _table(
    headers: tuple[str, ...],
    rows: tuple[tuple[str, ...], ...],
) -> str:
    if not rows:
        return '<p class="empty">No rows.</p>'
    head = "".join(f"<th>{escape(header)}</th>" for header in headers)
    body = "".join(
        "<tr>"
        + "".join(f"<td>{escape(cell)}</td>" for cell in row)
        + "</tr>"
        for row in rows
    )
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _kpi(label: str, value: str, hint: str = "") -> str:
    hint_html = f'<span class="hint">{escape(hint)}</span>' if hint else ""
    return (
        f'<div class="kpi"><span class="kpi-label">{escape(label)}</span>'
        f'<strong>{escape(value)}</strong>{hint_html}</div>'
    )


def _usage_rows(report: UsageReport, limit: int = 12) -> tuple[tuple[str, ...], ...]:
    return tuple(
        (
            item.skill,
            str(item.calls),
            str(len(item.devices)),
            f"{item.usage_score:.3f}",
            "-" if item.search_bias is None else f"{item.search_bias:.3f}",
            item.last_used.date().isoformat() if item.last_used is not None else "-",
        )
        for item in report.skills[:limit]
    )


def _finding_rows(report: AuditReport, limit: int = 20) -> tuple[tuple[str, ...], ...]:
    return tuple(
        (
            finding.severity,
            finding.code,
            finding.asset or "-",
            finding.path or "-",
            finding.message,
        )
        for finding in report.findings[:limit]
    )


def _discovery_rows(report: DiscoveryReport) -> tuple[tuple[str, ...], ...]:
    return tuple(
        (
            skill.name,
            skill.location,
            skill.kind,
            "yes" if skill.valid else "no",
            skill.management,
            skill.released_version or "-",
        )
        for skill in report.skills
        if skill.kind in {"unmanaged", "external", "broken_link"}
    )


def _render_dashboard(data: DashboardData) -> str:
    generated = data.generated_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
    central = _central_skills(data.discovery)
    released = sum(1 for skill in central if skill.management == "released")
    usage_table = _table(
        ("skill", "reads", "devices", "usage score", "search bias", "last used"),
        _usage_rows(data.usage),
    )
    findings_table = _table(
        ("severity", "code", "asset", "path", "detail"),
        _finding_rows(data.audit),
    )
    discovery_table = _table(
        ("skill", "location", "kind", "valid", "management", "released"),
        _discovery_rows(data.discovery),
    )
    status_class = "ok" if data.audit.status == "pass" else data.audit.status
    if data.audit.status == "warn":
        status_class = "warn"
    elif data.audit.status == "fail":
        status_class = "fail"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Skill Library Dashboard</title>
<style>
:root {{
  color-scheme: dark;
  --bg: #0b1020;
  --panel: #141a2e;
  --panel-2: #1b2340;
  --text: #e7ecff;
  --muted: #8e9ab8;
  --border: #2a3452;
  --accent: #7c9cff;
  --success: #4ade80;
  --warning: #fbbf24;
  --error: #f87171;
}}
@media (prefers-color-scheme: light) {{
  :root {{
    color-scheme: light;
    --bg: #f5f7fb;
    --panel: #ffffff;
    --panel-2: #eef2fb;
    --text: #17203a;
    --muted: #60708f;
    --border: #d8e0f0;
    --accent: #3b5bdb;
    --success: #15803d;
    --warning: #b45309;
    --error: #b91c1c;
  }}
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0; padding: 32px;
  background: var(--bg); color: var(--text);
  font: 14px/1.5 Inter, ui-sans-serif, system-ui, -apple-system, sans-serif;
}}
main {{ max-width: 1220px; margin: 0 auto; }}
header {{
  display: flex; justify-content: space-between; gap: 24px;
  align-items: flex-end; margin-bottom: 24px;
}}
h1 {{ margin: 0 0 6px; font-size: 28px; letter-spacing: -0.02em; }}
h2 {{ font-size: 18px; margin: 0 0 16px; }}
.muted, .hint, .empty {{ color: var(--muted); }}
.hint {{ display: block; font-size: 12px; }}
.badge {{
  display: inline-block; padding: 4px 9px; border-radius: 999px;
  font-size: 12px; font-weight: 600;
}}
.badge.ok {{
  color: var(--success);
  background: color-mix(in srgb, var(--success) 15%, transparent);
}}
.badge.warn {{
  color: var(--warning);
  background: color-mix(in srgb, var(--warning) 15%, transparent);
}}
.badge.fail {{
  color: var(--error);
  background: color-mix(in srgb, var(--error) 15%, transparent);
}}
.kpis {{
  display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 12px; margin-bottom: 20px;
}}
.kpi, .card {{
  background: var(--panel); border: 1px solid var(--border);
  border-radius: 14px;
}}
.kpi {{ padding: 16px; }}
.kpi-label {{
  display: block; color: var(--muted); font-size: 12px; margin-bottom: 8px;
}}
.kpi strong {{ font-size: 26px; letter-spacing: -0.03em; }}
.card {{ padding: 20px; overflow: hidden; margin-bottom: 16px; }}
.composite {{ display: block; width: 100%; height: auto; }}
.panel {{
  fill: var(--panel-2); stroke: var(--border); stroke-width: 1;
}}
.panel-title {{ fill: var(--text); font-size: 12px; font-weight: 700; }}
.panel-label {{ fill: var(--text); font-size: 10.5px; }}
.panel-value {{ fill: var(--muted); font-size: 10px; }}
.panel-tick {{ fill: var(--muted); font-size: 9px; }}
.muted-svg {{ fill: var(--muted); font-size: 11px; }}
.segment-text {{ fill: #081021; font-size: 10px; font-weight: 700; }}
.primary-bar {{ fill: var(--accent); opacity: .9; }}
.priority-bar {{ fill: var(--warning); opacity: .85; }}
.axis {{ stroke: var(--border); stroke-width: 1; }}
table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
th {{ color: var(--muted); font-weight: 600; text-align: left; }}
th, td {{
  padding: 9px 8px; border-bottom: 1px solid var(--border);
  vertical-align: top;
}}
tr:last-child td {{ border-bottom: 0; }}
@media (max-width: 820px) {{ body {{ padding: 18px; }} }}
</style>
</head>
<body>
<main>
<header>
  <div>
    <h1>Skill Library Dashboard</h1>
    <div class="muted">{escape(data.skills_root)} · {escape(generated)}</div>
  </div>
  <span class="badge {escape(status_class)}">audit {escape(data.audit.status)}</span>
</header>
<section class="kpis">
  {_kpi("Managed skills", str(len(central)))}
  {_kpi("Released", str(released))}
  {_kpi("Reads", str(data.usage.total_calls))}
  {_kpi("Devices", str(len(data.usage.devices)))}
  {_kpi("Search queries", str(data.usage.search_queries))}
  {_kpi("Audit findings", f"{data.audit.errors}E / {data.audit.warnings}W")}
</section>
<section class="card">
  <h2>Composite library overview</h2>
  <p class="muted">Top skills · 14-day activity · score/search priority ·
  agent roots · management state · discovery and audit status.</p>
  {_composite_svg(data)}
</section>
<section class="card">
  <h2>Usage detail</h2>
  {usage_table}
</section>
<section class="card">
  <h2>Audit findings</h2>
  {findings_table}
</section>
<section class="card">
  <h2>Discovered unmanaged / broken entries</h2>
  {discovery_table}
</section>
</main>
</body>
</html>
"""


def write_dashboard(
    *,
    output: Path | str,
    skills_root: Path | str,
    database: Path | str,
    repo: Path | str,
    event_log: Path | None = None,
    shared_ledger: Path | None = None,
    output_format: str = "html",
) -> VisualizationResult:
    """Build statistics and write a self-contained HTML or SVG dashboard."""
    if output_format not in {"html", "svg"}:
        raise ValueError("output_format must be 'html' or 'svg'")
    data = build_dashboard_data(
        skills_root=skills_root,
        database=database,
        repo=repo,
        event_log=event_log,
        shared_ledger=shared_ledger,
    )
    target = Path(output).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    rendered = (
        _render_dashboard(data)
        if output_format == "html"
        else _standalone_svg(data)
    )
    target.write_text(rendered, encoding="utf-8")
    central = _central_skills(data.discovery)
    released = sum(1 for skill in central if skill.management == "released")
    return VisualizationResult(
        output=str(target),
        generated_at=data.generated_at.isoformat(),
        status=data.audit.status,
        managed=len(central),
        released=released,
        reads=data.usage.total_calls,
        devices=len(data.usage.devices),
        audit_errors=data.audit.errors,
        audit_warnings=data.audit.warnings,
    )
