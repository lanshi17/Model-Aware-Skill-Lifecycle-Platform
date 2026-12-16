#!/usr/bin/env python3
"""Complete the real local SkillRegistry takeover with normal user permissions.

Run this on the machine (outside the coding sandbox) after the workspace has
been synced to the installed platform checkout. It is idempotent and never
pushes the personal skills library repository.
"""

from __future__ import annotations

import argparse
import json
import os
import pwd
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any


def _passwd_home() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def _canonical(record: dict[str, Any]) -> str:
    return json.dumps(record, ensure_ascii=False, sort_keys=True)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        value = json.loads(line)
        if isinstance(value, dict):
            records.append(value)
    return records


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.write_text(
        "".join(_canonical(record) + "\n" for record in records),
        encoding="utf-8",
    )


def _merge_ledgers(skills_root: Path, platform_runtime: Path) -> None:
    legacy = skills_root / ".skill-lifecycle.jsonl"
    current = skills_root / ".skill-registry.jsonl"
    if not legacy.exists():
        print("ledger: no legacy .skill-lifecycle.jsonl, skipping")
        return
    old_records = _read_jsonl(legacy)
    new_records = _read_jsonl(current)
    old_lines = {_canonical(record) for record in old_records}
    new_lines = {_canonical(record) for record in new_records}
    if old_lines <= new_lines:
        print("ledger: legacy history already merged")
        return
    backup = platform_runtime / "ledger-pre-migration.jsonl"
    if not backup.exists() and current.exists():
        platform_runtime.mkdir(parents=True, exist_ok=True)
        backup.write_bytes(current.read_bytes())
    old_pairs = {(record.get("event"), record.get("skill")) for record in old_records}
    merged = list(old_records)
    seen = set(old_lines)
    for record in new_records:
        pair = (record.get("event"), record.get("skill"))
        if record.get("event") in {"skill.added", "skill.imported"} and pair in old_pairs:
            continue
        line = _canonical(record)
        if line in seen:
            continue
        seen.add(line)
        merged.append(record)
    merged.sort(key=lambda record: str(record.get("ts", "")))
    _write_jsonl(current, merged)
    print(
        f"ledger: merged legacy={len(old_records)} new={len(new_records)} "
        f"-> {len(merged)} records"
    )


def _merge_shared_ledger(skills_root: Path) -> None:
    legacy = skills_root / ".skill-lifecycle-shared"
    current = skills_root / ".skill-registry-shared"
    if not legacy.exists():
        print("shared ledger: no legacy directory, skipping")
        return
    if not current.exists():
        legacy.rename(current)
        print("shared ledger: renamed .skill-lifecycle-shared -> .skill-registry-shared")
        return
    changed = False
    for source in sorted(legacy.iterdir()):
        if not source.is_file():
            continue
        target = current / source.name
        if not target.exists():
            shutil.copy2(source, target)
            changed = True
            continue
        old_records = _read_jsonl(target)
        old_lines = {_canonical(record) for record in old_records}
        incoming = [
            record
            for record in _read_jsonl(source)
            if _canonical(record) not in old_lines
        ]
        if incoming:
            records = old_records + incoming
            records.sort(key=lambda record: str(record.get("ts", "")))
            _write_jsonl(target, records)
            changed = True
    print(
        "shared ledger: merged legacy shards"
        if changed
        else "shared ledger: already present"
    )


def _update_gitignore(skills_root: Path) -> None:
    path = skills_root / ".gitignore"
    if not path.exists():
        path.write_text(".skill-registry.jsonl\n", encoding="utf-8")
        return
    text = path.read_text(encoding="utf-8")
    if ".skill-registry.jsonl" in text:
        print(".gitignore: already ignores .skill-registry.jsonl")
        return
    old = (
        "# skill-lifecycle ledger (local telemetry, never committed)\n"
        ".skill-lifecycle.jsonl"
    )
    new = (
        "# skill-registry ledger (local telemetry, never committed)\n"
        ".skill-registry.jsonl\n"
        "# legacy skill-lifecycle ledger (never committed)\n"
        ".skill-lifecycle.jsonl"
    )
    if old in text:
        text = text.replace(old, new, 1)
    else:
        text = text.rstrip() + "\n\n# SkillRegistry local telemetry\n.skill-registry.jsonl\n"
    path.write_text(text, encoding="utf-8")
    print(".gitignore: added .skill-registry.jsonl")


def _run(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        argv,
        cwd=str(cwd),
        env=env,
        text=True,
        capture_output=True,
    )
    if check and completed.returncode != 0:
        if completed.stdout:
            print(completed.stdout, end="")
        if completed.stderr:
            print(completed.stderr, end="", file=sys.stderr)
        raise SystemExit(f"command failed ({completed.returncode}): {' '.join(argv)}")
    return completed


def _approve_pending(
    cli: Path,
    platform_dir: Path,
    env: dict[str, str],
    reviewer: str,
) -> None:
    listed = _run(
        [str(cli), "list", "--all", "--json"],
        cwd=platform_dir,
        env=env,
    )
    records = json.loads(listed.stdout)
    approved = 0
    for record in records:
        name = record.get("name")
        if not isinstance(name, str):
            continue
        for candidate in record.get("candidates", []):
            version = candidate.get("version")
            if not isinstance(version, str):
                continue
            completed = _run(
                [
                    str(cli),
                    "approve",
                    name,
                    version,
                    "--reviewer",
                    reviewer,
                    "--reason",
                    "initial takeover from installed skills",
                ],
                cwd=platform_dir,
                env=env,
                check=False,
            )
            if completed.returncode != 0:
                print(completed.stdout, end="")
                print(completed.stderr, end="", file=sys.stderr)
                raise SystemExit(f"approve failed for {name}@{version}")
            print(f"approved: {name}@{version}")
            approved += 1
    print(f"approvals applied: {approved}")


def main() -> int:
    home = _passwd_home()
    parser = argparse.ArgumentParser()
    parser.add_argument("--skills-root", type=Path, default=home / ".agents" / "skills")
    parser.add_argument(
        "--platform-dir",
        type=Path,
        default=home / ".local" / "share" / "skill-lifecycle-platform",
    )
    default_reviewer = os.environ.get("USER") or pwd.getpwuid(os.getuid()).pw_name
    parser.add_argument("--reviewer", default=default_reviewer)
    parser.add_argument("--skip-timer", action="store_true")
    args = parser.parse_args()

    skills_root: Path = args.skills_root.expanduser()
    platform_dir: Path = args.platform_dir.expanduser()
    runtime = platform_dir / ".skill-registry"
    cli = home / ".local" / "bin" / "skill-registry"
    if not cli.exists():
        found = shutil.which("skill-registry")
        if not found:
            raise SystemExit("skill-registry CLI not found; run scripts/bootstrap.sh first")
        cli = Path(found)
    if not skills_root.is_dir():
        raise SystemExit(f"skills root does not exist: {skills_root}")
    if not runtime.is_dir():
        raise SystemExit(
            f"platform runtime missing: {runtime}; run scripts/bootstrap.sh first"
        )

    env = dict(os.environ)
    env["HOME"] = str(home)
    env["XDG_CONFIG_HOME"] = str(home / ".config")
    env["XDG_DATA_HOME"] = str(home / ".local" / "share")
    env["XDG_CACHE_HOME"] = str(home / ".cache")
    env["XDG_STATE_HOME"] = str(home / ".local" / "state")
    runtime_dir = Path(f"/run/user/{os.getuid()}")
    if runtime_dir.exists():
        env["XDG_RUNTIME_DIR"] = str(runtime_dir)
    env["SKILL_REGISTRY_SKILLS_ROOT"] = str(skills_root)
    env.setdefault("PATH", "")
    env["PATH"] = f"{home / '.local' / 'bin'}:{env['PATH']}"

    _merge_ledgers(skills_root, runtime)
    _merge_shared_ledger(skills_root)
    _update_gitignore(skills_root)

    _run(
        [str(cli), "library", "install-bootstrap", "--skills-root", str(skills_root), "--json"],
        cwd=platform_dir,
        env=env,
    )
    _approve_pending(cli, platform_dir, env, args.reviewer)

    for argv in (
        [str(cli), "events", "install-hook", "--json"],
        [str(cli), "events", "share", "--json"],
        [str(cli), "agents", "sync", "--json"],
    ):
        completed = _run(argv, cwd=platform_dir, env=env, check=False)
        if completed.stdout:
            print(completed.stdout, end="")
        if completed.returncode != 0 and completed.stderr:
            print(completed.stderr, end="", file=sys.stderr)
        if completed.returncode != 0 and argv[2] == "sync" and argv[1] == "agents":
            raise SystemExit("agent root sync failed")
        if completed.returncode != 0 and argv[1] == "events" and argv[2] == "share":
            print("warning: shared ledger backfill failed", file=sys.stderr)

    if not args.skip_timer:
        timer = _run(
            [str(cli), "events", "install-timer", "--json"],
            cwd=platform_dir,
            env=env,
            check=False,
        )
        if timer.returncode != 0:
            print(
                "warning: sync timer could not be installed (continuing)",
                file=sys.stderr,
            )
        elif timer.stdout:
            print(timer.stdout, end="")

    legacy_timer = home / ".config" / "systemd" / "user" / "skill-lifecycle-sync.timer"
    if legacy_timer.exists():
        disabled = _run(
            ["systemctl", "--user", "disable", "--now", "skill-lifecycle-sync.timer"],
            cwd=platform_dir,
            env=env,
            check=False,
        )
        if disabled.returncode == 0:
            print("legacy sync timer disabled")
        else:
            print(
                "warning: legacy skill-lifecycle-sync.timer still present; "
                "disable it manually if active",
                file=sys.stderr,
            )

    legacy_hook = home / ".omp" / "agent" / "hooks" / "post" / "skill-lifecycle.js"
    if legacy_hook.exists():
        backup = legacy_hook.with_name("skill-lifecycle.js.legacy")
        legacy_hook.rename(backup)
        print(f"legacy hook parked as {backup.name}")

    for argv in (
        [str(cli), "discover", "--json"],
        [str(cli), "audit", "--json"],
        [str(cli), "visualize", "--output", ".skill-registry/dashboard.html", "--json"],
    ):
        completed = _run(argv, cwd=platform_dir, env=env, check=False)
        if completed.stdout:
            print(completed.stdout, end="")
        if completed.stderr:
            print(completed.stderr, end="", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
