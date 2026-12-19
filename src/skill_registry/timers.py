"""Install the periodic shared-ledger sync as a systemd user timer."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from skill_registry.domain.errors import LifecycleError
from skill_registry.events import default_skills_root, resolve_shared_ledger

_TIMER_NAME = "skill-registry-sync.timer"
_SERVICE_NAME = "skill-registry-sync.service"
_AUTOMATION_SERVICE_NAME = "skill-registry-automation.service"
_OFF_VALUES = frozenset({"0", "off", "false", "none"})


class SyncTimerError(LifecycleError):
    """The periodic sync timer could not be installed or enabled."""


class AutomationServiceError(LifecycleError):
    """The event-driven automation service unit could not be installed."""


@dataclass(frozen=True)
class SyncTimerReport:
    """Paths and activation state of the installed sync timer units."""

    service: str
    timer: str
    enabled: bool
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class AutomationServiceReport:
    """Paths and activation state of the event-driven automation service."""

    service: str
    enabled: bool
    notes: tuple[str, ...] = ()


def _default_unit_dir() -> Path:
    config = os.environ.get("XDG_CONFIG_HOME")
    base = Path(config).expanduser() if config else Path.home() / ".config"
    return base / "systemd" / "user"


def _resolve_executable(executable: str | None) -> str:
    raw = executable or shutil.which("skill-registry") or sys.argv[0]
    path = Path(raw).expanduser()
    if path.is_absolute():
        return str(path)
    found = shutil.which(raw)
    if found:
        return found
    return str(path.resolve())


def render_service(executable: str) -> str:
    return (
        "[Unit]\n"
        "Description=Skill Lifecycle shared ledger sync\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        "TimeoutStartSec=180\n"
        f"ExecStart={executable} events sync --json\n"
    )


def render_timer(interval_seconds: int) -> str:
    return (
        "[Unit]\n"
        "Description=Periodic Skill Lifecycle shared ledger sync\n\n"
        "[Timer]\n"
        "OnBootSec=1min\n"
        f"OnUnitActiveSec={interval_seconds}s\n"
        "AccuracySec=30s\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def render_automation_service(
    executable: str,
    *,
    skills_root: Path | str,
    repo: Path | str,
    database: Path | str,
    reviewer: str,
    evaluator_command: str | None = None,
    evaluator_timeout: float = 600.0,
) -> str:
    arguments = [
        executable,
        "automation",
        "watch",
        "--json",
        "--skills-root",
        str(Path(skills_root).expanduser()),
        "--repo",
        str(Path(repo).expanduser()),
        "--database",
        str(Path(database).expanduser()),
        "--reviewer",
        reviewer,
    ]
    if evaluator_command:
        arguments.extend(
            [
                "--candidate-evaluator-command",
                evaluator_command,
                "--evaluator-timeout",
                f"{evaluator_timeout:g}",
            ]
        )
    command = shlex.join(arguments)
    return (
        "[Unit]\n"
        "Description=SkillRegistry event-driven skill library automation\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={command}\n"
        "Restart=on-failure\n"
        "RestartSec=5\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def install_automation_service(
    *,
    skills_root: Path | str,
    repo: Path | str,
    database: Path | str,
    reviewer: str = "skill-registry-automation",
    evaluator_command: str | None = None,
    evaluator_timeout: float = 600.0,
    executable: str | None = None,
    unit_dir: Path | str | None = None,
    enable: bool = True,
) -> AutomationServiceReport:
    """Write and optionally enable the event-driven automation service."""
    directory = (
        Path(unit_dir).expanduser()
        if unit_dir is not None
        else _default_unit_dir()
    )
    service_path = directory / _AUTOMATION_SERVICE_NAME
    service_text = render_automation_service(
        _resolve_executable(executable),
        skills_root=skills_root,
        repo=repo,
        database=database,
        reviewer=reviewer,
        evaluator_command=evaluator_command,
        evaluator_timeout=evaluator_timeout,
    )
    try:
        directory.mkdir(parents=True, exist_ok=True)
        service_path.write_text(service_text, encoding="utf-8")
    except OSError as exc:
        raise AutomationServiceError(
            f"could not write automation unit in {directory}: {exc}"
        ) from exc
    if not enable:
        return AutomationServiceReport(str(service_path), False)
    systemctl = shutil.which("systemctl")
    if systemctl is None:
        return AutomationServiceReport(
            str(service_path),
            False,
            ("systemctl is unavailable; automation unit written but not enabled",),
        )
    for args in (
        ("daemon-reload",),
        ("enable", "--now", _AUTOMATION_SERVICE_NAME),
    ):
        try:
            result = subprocess.run(
                [systemctl, "--user", *args],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as exc:
            return AutomationServiceReport(
                str(service_path),
                False,
                (f"systemctl --user {' '.join(args)} failed: {exc}",),
            )
        if result.returncode != 0:
            detail = (
                result.stderr.strip() or result.stdout.strip() or "systemctl failed"
            )
            return AutomationServiceReport(
                str(service_path),
                False,
                (
                    f"systemctl --user {' '.join(args)} failed: {detail}",
                ),
            )
    return AutomationServiceReport(str(service_path), True)


def ensure_sync_timer(
    skills_root: Path | str | None = None,
    shared_ledger: Path | str | None = None,
    *,
    interval_seconds: int = 300,
) -> SyncTimerReport | None:
    """Install the timer when a shared ledger and systemd user session exist."""
    override = os.environ.get("SKILL_REGISTRY_SYNC_TIMER", "").strip().lower()
    if override in _OFF_VALUES:
        return None
    root = (
        default_skills_root()
        if skills_root is None
        else Path(skills_root).expanduser()
    )
    if resolve_shared_ledger(shared_ledger, skills_root=root) is None:
        return None
    if shutil.which("systemctl") is None:
        return None
    return install_sync_timer(interval_seconds=interval_seconds)


def install_sync_timer(
    *,
    interval_seconds: int = 300,
    unit_dir: Path | str | None = None,
    executable: str | None = None,
    enable: bool = True,
) -> SyncTimerReport:
    """Write the systemd user units and optionally enable the timer."""
    if interval_seconds < 60:
        raise SyncTimerError("--interval-seconds must be at least 60")
    directory = (
        Path(unit_dir).expanduser()
        if unit_dir is not None
        else _default_unit_dir()
    )
    service_path = directory / _SERVICE_NAME
    timer_path = directory / _TIMER_NAME
    service_text = render_service(_resolve_executable(executable))
    timer_text = render_timer(interval_seconds)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        service_path.write_text(service_text, encoding="utf-8")
        timer_path.write_text(timer_text, encoding="utf-8")
    except OSError as exc:
        raise SyncTimerError(
            f"could not write timer units in {directory}: {exc}"
        ) from exc
    if not enable:
        return SyncTimerReport(str(service_path), str(timer_path), False)
    systemctl = shutil.which("systemctl")
    if systemctl is None:
        return SyncTimerReport(
            str(service_path),
            str(timer_path),
            False,
            ("systemctl is unavailable; timer units written but not enabled",),
        )
    for args in (("daemon-reload",), ("enable", "--now", _TIMER_NAME)):
        try:
            result = subprocess.run(
                [systemctl, "--user", *args],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as exc:
            return SyncTimerReport(
                str(service_path),
                str(timer_path),
                False,
                (f"systemctl --user {' '.join(args)} failed: {exc}",),
            )
        if result.returncode != 0:
            detail = (
                result.stderr.strip() or result.stdout.strip() or "systemctl failed"
            )
            return SyncTimerReport(
                str(service_path),
                str(timer_path),
                False,
                (f"systemctl --user {' '.join(args)} failed: {detail}",),
            )
    return SyncTimerReport(str(service_path), str(timer_path), True)
