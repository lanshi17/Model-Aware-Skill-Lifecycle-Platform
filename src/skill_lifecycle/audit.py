"""Audit central skills, registry releases, agent links, and telemetry."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from skill_lifecycle.agents import plan_agent_roots
from skill_lifecycle.discovery import DiscoveryError, DiscoveryReport, discover_skills
from skill_lifecycle.domain.errors import LifecycleError
from skill_lifecycle.events import (
    LifecycleEvent,
    default_hook_destination,
    hook_source,
    resolve_event_log,
)
from skill_lifecycle.installed import (
    InstalledSkill,
    content_hash,
    scan_installed,
)
from skill_lifecycle.storage.git import GitContentStore
from skill_lifecycle.storage.records import RecordStatus, SkillRecord
from skill_lifecycle.storage.sqlite import SqliteMetadataRegistry

_LEGACY_ARTIFACTS = (
    ".skill-usage.jsonl",
    ".skill-usage-remote",
    "skill-usage",
    "skill-router",
    ".skill-tiers.json",
    ".skill-tiers-pins.txt",
    "assets/skill-usage.svg",
)


@dataclass(frozen=True)
class AuditFinding:
    """One actionable audit result."""

    severity: str
    code: str
    message: str
    asset: str | None = None
    path: str | None = None


@dataclass(frozen=True)
class AuditReport:
    """Skill-library audit summary and findings."""

    skills_root: str
    database: str
    repo: str
    event_log: str | None
    status: str
    errors: int
    warnings: int
    discovered: int
    managed: int
    findings: tuple[AuditFinding, ...]


def _clean_message(message: str, limit: int = 240) -> str:
    one_line = " ".join(message.split())
    if len(one_line) <= limit:
        return one_line
    return f"{one_line[: limit - 3]}..."


def _finding(
    severity: str,
    code: str,
    message: str,
    *,
    asset: str | None = None,
    path: Path | str | None = None,
) -> AuditFinding:
    return AuditFinding(
        severity=severity,
        code=code,
        message=_clean_message(message),
        asset=asset,
        path=None if path is None else str(path),
    )


def _scan_central(
    root: Path,
    findings: list[AuditFinding],
) -> dict[str, InstalledSkill]:
    if not root.is_dir():
        findings.append(
            _finding(
                "error",
                "skills_root_missing",
                "managed skills root does not exist",
                path=root,
            )
        )
        return {}
    try:
        skills = scan_installed(root)
    except LifecycleError as exc:
        findings.append(
            _finding(
                "error",
                "skills_root_unreadable",
                str(exc),
                path=root,
            )
        )
        return {}
    scanned: dict[str, InstalledSkill] = {}
    for skill in skills:
        scanned[skill.name] = skill
        if not skill.valid:
            findings.append(
                _finding(
                    "error",
                    "invalid_skill",
                    skill.error or "skill bundle is invalid",
                    asset=skill.name,
                    path=skill.path,
                )
            )
    return scanned


def _registry_records(
    database: Path,
    findings: list[AuditFinding],
) -> dict[str, SkillRecord]:
    if not database.exists():
        findings.append(
            _finding(
                "error",
                "registry_missing",
                "metadata registry database does not exist",
                path=database,
            )
        )
        return {}
    with SqliteMetadataRegistry(database) as registry:
        records = registry.list_skills()
    return {record.name: record for record in records}


def _content_store(
    repo: Path,
    findings: list[AuditFinding],
) -> GitContentStore | None:
    if not repo.is_dir() or not ((repo / ".git").exists() or (repo / "HEAD").exists()):
        findings.append(
            _finding(
                "error",
                "content_store_missing",
                "Git content store is unavailable",
                path=repo,
            )
        )
        return None
    return GitContentStore(repo)


def _released_skill_findings(
    record: SkillRecord,
    installed: InstalledSkill | None,
    store: GitContentStore | None,
    findings: list[AuditFinding],
) -> None:
    current = record.release.current
    if current is None:
        findings.append(
            _finding(
                "warning",
                "unreleased_skill",
                "active skill has no released revision",
                asset=record.name,
            )
        )
        return
    if installed is None:
        findings.append(
            _finding(
                "error",
                "missing_source",
                f"released version {current.version} has no installed source",
                asset=record.name,
            )
        )
        return
    if not installed.valid or store is None:
        return
    try:
        release_files = store.read_revision(current.content_ref)
    except LifecycleError as exc:
        findings.append(
            _finding(
                "error",
                "release_content_missing",
                f"released version {current.version} content is unreadable: {exc}",
                asset=record.name,
                path=current.content_ref.path,
            )
        )
        return
    expected = content_hash(release_files)
    if expected != installed.content_hash:
        findings.append(
            _finding(
                "error",
                "content_drift",
                f"installed content differs from released version {current.version}",
                asset=record.name,
                path=installed.path,
            )
        )


def _record_findings(
    records: dict[str, SkillRecord],
    installed: dict[str, InstalledSkill],
    store: GitContentStore | None,
    findings: list[AuditFinding],
) -> None:
    for name, record in sorted(records.items()):
        installed_skill = installed.get(name)
        if record.status is RecordStatus.RETIRED:
            if installed_skill is not None:
                findings.append(
                    _finding(
                        "warning",
                        "retired_skill_present",
                        "retired skill is still installed in the central library",
                        asset=name,
                        path=installed_skill.path,
                    )
                )
            continue
        if record.candidates:
            versions = ", ".join(candidate.version for candidate in record.candidates)
            findings.append(
                _finding(
                    "warning",
                    "pending_candidates",
                    f"pending candidate versions: {versions}",
                    asset=name,
                )
            )
        _released_skill_findings(record, installed_skill, store, findings)
    for name, installed_skill in sorted(installed.items()):
        record_or_none = records.get(name)
        if record_or_none is None:
            findings.append(
                _finding(
                    "warning",
                    "unregistered_skill",
                    "installed skill has no registry record",
                    asset=name,
                    path=installed_skill.path,
                )
            )
        elif (
            record_or_none.status is RecordStatus.ACTIVE
            and record_or_none.release.current is None
        ):
            findings.append(
                _finding(
                    "warning",
                    "pending_skill",
                    "installed skill has no released revision",
                    asset=name,
                    path=installed_skill.path,
                )
            )


def _agent_findings(
    *,
    skills_root: Path,
    database: Path,
    findings: list[AuditFinding],
) -> None:
    try:
        plan = plan_agent_roots(skills_root=skills_root, database=database)
    except LifecycleError as exc:
        findings.append(
            _finding(
                "error",
                "agent_roots_unavailable",
                str(exc),
                path=skills_root,
            )
        )
        return
    for report in plan.roots:
        if report.missing:
            findings.append(
                _finding(
                    "warning",
                    "agent_missing_links",
                    f"{len(report.missing)} released skill links are missing",
                    path=report.path,
                )
            )
        if report.stale:
            findings.append(
                _finding(
                    "warning",
                    "agent_stale_links",
                    f"{len(report.stale)} stale/broken links point into the central library",
                    path=report.path,
                )
            )
        if report.conflicts:
            findings.append(
                _finding(
                    "error",
                    "agent_conflicts",
                    f"{len(report.conflicts)} real entries block desired skill links",
                    path=report.path,
                )
            )
        if report.errors:
            findings.append(
                _finding(
                    "error",
                    "agent_sync_errors",
                    "; ".join(report.errors),
                    path=report.path,
                )
            )


def _discovery_findings(
    report: DiscoveryReport,
    findings: list[AuditFinding],
) -> int:
    for skill in report.skills:
        if skill.kind not in {"unmanaged", "external"}:
            continue
        detail = f"{skill.kind} skill discovered in {skill.location}"
        if skill.error:
            detail = f"{detail}: {skill.error}"
        findings.append(
            _finding(
                "warning",
                "unmanaged_skill",
                detail,
                asset=skill.name,
                path=skill.path,
            )
        )
    for name in report.duplicate_names:
        findings.append(
            _finding(
                "warning",
                "duplicate_skill",
                "skill with this name appears in multiple source locations",
                asset=name,
            )
        )
    return len(report.skills)


def _hook_findings(findings: list[AuditFinding]) -> None:
    target = default_hook_destination()
    source = hook_source()
    if not target.exists():
        findings.append(
            _finding(
                "warning",
                "hook_missing",
                "post-tool skill read hook is not installed",
                path=target,
            )
        )
        return
    try:
        if target.read_bytes() != source.read_bytes():
            findings.append(
                _finding(
                    "warning",
                    "hook_stale",
                    "installed hook differs from the bundled hook",
                    path=target,
                )
            )
    except OSError as exc:
        findings.append(
            _finding(
                "warning",
                "hook_unreadable",
                f"installed hook could not be read: {exc}",
                path=target,
            )
        )


def _invalid_event_line(line: str) -> bool:
    if not line.strip():
        return False
    try:
        payload: object = json.loads(line)
        LifecycleEvent.model_validate(payload)
    except (json.JSONDecodeError, TypeError, ValueError, ValidationError):
        return True
    return False


def _event_ledger_findings(
    *,
    skills_root: Path,
    event_log: Path | None,
    findings: list[AuditFinding],
) -> Path | None:
    path = resolve_event_log(event_log, skills_root=skills_root)
    if path is None:
        findings.append(
            _finding(
                "warning",
                "event_ledger_disabled",
                "event ledger is disabled by environment configuration",
            )
        )
        return None
    if not path.exists():
        findings.append(
            _finding(
                "warning",
                "event_ledger_missing",
                "event ledger does not exist",
                path=path,
            )
        )
        return path
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        findings.append(
            _finding(
                "error",
                "event_ledger_unreadable",
                f"event ledger could not be read: {exc}",
                path=path,
            )
        )
        return path
    malformed = sum(1 for line in text.splitlines() if _invalid_event_line(line))
    if malformed:
        findings.append(
            _finding(
                "error",
                "event_ledger_malformed",
                f"{malformed} ledger line(s) are not valid lifecycle events",
                path=path,
            )
        )
    return path


def _legacy_findings(root: Path, findings: list[AuditFinding]) -> None:
    for relative in _LEGACY_ARTIFACTS:
        path = root / relative
        if path.exists() or path.is_symlink():
            findings.append(
                _finding(
                    "warning",
                    "legacy_artifact",
                    "retired skill-usage/router artifact is still present",
                    path=path,
                )
            )


def _sorted_findings(findings: list[AuditFinding]) -> tuple[AuditFinding, ...]:
    rank = {"error": 0, "warning": 1}
    return tuple(
        sorted(
            findings,
            key=lambda item: (
                rank.get(item.severity, 2),
                item.code,
                item.asset or "",
                item.path or "",
            ),
        )
    )


def build_audit_report(
    *,
    skills_root: Path | str,
    database: Path | str,
    repo: Path | str,
    event_log: Path | None = None,
) -> AuditReport:
    """Audit filesystem, registry, agent links, hook, and event ledger."""
    root = Path(skills_root).expanduser().resolve()
    database_path = Path(database).expanduser()
    repo_path = Path(repo).expanduser()
    findings: list[AuditFinding] = []
    installed = _scan_central(root, findings)
    records = _registry_records(database_path, findings)
    store = _content_store(repo_path, findings)
    _record_findings(records, installed, store, findings)
    _agent_findings(
        skills_root=root,
        database=database_path,
        findings=findings,
    )
    discovered = 0
    if root.is_dir():
        try:
            discovery = discover_skills(
                skills_root=root,
                database=database_path,
            )
        except DiscoveryError as exc:
            findings.append(
                _finding(
                    "error",
                    "discovery_unavailable",
                    str(exc),
                    path=root,
                )
            )
        else:
            discovered = _discovery_findings(discovery, findings)
    _hook_findings(findings)
    ledger_path = _event_ledger_findings(
        skills_root=root,
        event_log=event_log,
        findings=findings,
    )
    _legacy_findings(root, findings)
    ordered = _sorted_findings(findings)
    errors = sum(1 for finding in ordered if finding.severity == "error")
    warnings = sum(1 for finding in ordered if finding.severity == "warning")
    status = "fail" if errors else ("warn" if warnings else "pass")
    return AuditReport(
        skills_root=str(root),
        database=str(database_path),
        repo=str(repo_path),
        event_log=None if ledger_path is None else str(ledger_path),
        status=status,
        errors=errors,
        warnings=warnings,
        discovered=discovered,
        managed=len(installed),
        findings=ordered,
    )
