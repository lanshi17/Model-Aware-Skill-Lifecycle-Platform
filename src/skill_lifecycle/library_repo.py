"""Reconcile the managed skill library Git repository during bootstrap."""

from __future__ import annotations

import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

from skill_lifecycle.docs_sync import (
    README_RELATIVE,
    SVG_RELATIVE,
    RepoDocsReport,
    refresh_repo_docs,
)
from skill_lifecycle.domain.errors import LifecycleError
from skill_lifecycle.events import (
    SharedLedgerShareResult,
    default_skills_root,
    share_events_with_shared_ledger,
)
from skill_lifecycle.library_bootstrap import (
    default_library_bootstrap_destination,
    install_library_bootstrap,
)


class LibraryRepoError(LifecycleError):
    """The skill library repository could not be inspected or updated."""


_POST_MERGE_MARKER = "# skill-lifecycle managed post-merge hook"
_POST_MERGE_HOOK = (
    "#!/bin/sh\n"
    f"{_POST_MERGE_MARKER}\n"
    'root="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"\n'
    'if [ -x "$root/bootstrap.sh" ]; then\n'
    '  "$root/bootstrap.sh" --no-repo-sync --no-approve '
    ">/dev/null 2>&1 || true\n"
    "fi\n"
)


@dataclass(frozen=True)
class LibraryRepoReport:
    """Outcome of pulling, committing, and pushing the library repository."""

    path: str
    is_git: bool
    branch: str | None = None
    upstream: str | None = None
    changed: bool = False
    committed: bool = False
    commit: str | None = None
    pushed: bool = False
    notes: tuple[str, ...] = ()


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise LibraryRepoError(f"git is unavailable: {exc}") from exc


def _git_repo_root(root: Path) -> Path | None:
    result = _git(root, "rev-parse", "--show-toplevel")
    if result.returncode != 0:
        return None
    top = Path(result.stdout.strip())
    try:
        resolved = top.resolve()
    except OSError:
        return None
    return resolved if resolved == root.resolve() else None


def _branch_and_upstream(repo: Path) -> tuple[str | None, str | None]:
    branch_result = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    branch = branch_result.stdout.strip()
    if branch_result.returncode != 0 or not branch or branch == "HEAD":
        return None, None
    upstream_result = _git(
        repo,
        "rev-parse",
        "--abbrev-ref",
        "--symbolic-full-name",
        "@{upstream}",
    )
    upstream = upstream_result.stdout.strip()
    if upstream_result.returncode != 0 or not upstream:
        return branch, None
    return branch, upstream


def _is_dirty(repo: Path) -> bool:
    result = _git(repo, "status", "--porcelain")
    return result.returncode == 0 and bool(result.stdout.strip())


def _post_merge_hook_path(repo: Path) -> Path | None:
    result = _git(repo, "rev-parse", "--git-path", "hooks/post-merge")
    raw = result.stdout.strip()
    if result.returncode != 0 or not raw:
        return None
    path = Path(raw)
    return path if path.is_absolute() else repo / path


def _install_post_merge_hook(repo: Path) -> None:
    target = _post_merge_hook_path(repo)
    if target is None:
        return
    try:
        if target.exists():
            existing = target.read_text(encoding="utf-8", errors="replace")
            if _POST_MERGE_MARKER not in existing:
                return
            if (
                existing == _POST_MERGE_HOOK
                and target.stat().st_mode & stat.S_IXUSR
            ):
                return
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(_POST_MERGE_HOOK, encoding="utf-8")
        target.chmod(0o755)
    except OSError:
        return


def _pull(repo: Path) -> list[str]:
    result = _git(repo, "pull", "--ff-only")
    if result.returncode == 0:
        return []
    detail = result.stderr.strip() or result.stdout.strip() or "git pull failed"
    return [f"skipped pull: {detail}"]


def _commit_launcher(
    repo: Path, relative_path: str
) -> tuple[bool, str | None, list[str]]:
    status = _git(repo, "status", "--porcelain", "--", relative_path)
    if status.returncode != 0:
        detail = status.stderr.strip() or status.stdout.strip() or "git status failed"
        return False, None, [f"could not inspect launcher: {detail}"]
    if not status.stdout.strip():
        return False, None, []
    email = _git(repo, "config", "user.email")
    name = _git(repo, "config", "user.name")
    if email.returncode != 0 or name.returncode != 0:
        return (
            True,
            None,
            ["launcher changed; commit skipped: git user identity is not configured"],
        )
    added = _git(repo, "add", "--", relative_path)
    if added.returncode != 0:
        detail = added.stderr.strip() or added.stdout.strip() or "git add failed"
        return True, None, [f"could not stage launcher: {detail}"]
    committed = _git(
        repo,
        "commit",
        "--only",
        "-m",
        "chore(bootstrap): refresh launcher from platform template",
        "--",
        relative_path,
    )
    if committed.returncode != 0:
        detail = (
            committed.stderr.strip()
            or committed.stdout.strip()
            or "git commit failed"
        )
        return True, None, [f"could not commit launcher: {detail}"]
    sha = _git(repo, "rev-parse", "HEAD")
    return True, sha.stdout.strip() or None, []


def install_library_bootstrap_in_repo(
    skills_root: Path | str | None = None,
    destination: Path | str | None = None,
    *,
    pull: bool = True,
    push: bool = True,
) -> tuple[Path, LibraryRepoReport]:
    """Install the launcher and reconcile the library repository when present."""
    root = (
        default_skills_root()
        if skills_root is None
        else Path(skills_root).expanduser()
    )
    target = (
        Path(destination).expanduser()
        if destination is not None
        else default_library_bootstrap_destination(root)
    )
    repo = _git_repo_root(root) if root.is_dir() else None
    if repo is None:
        installed = install_library_bootstrap(
            skills_root=root,
            destination=target,
        )
        return installed, LibraryRepoReport(
            path=str(root),
            is_git=False,
            notes=("not a git repository; launcher installed only",),
        )
    branch, upstream = _branch_and_upstream(repo)
    _install_post_merge_hook(repo)
    notes: list[str] = []
    if pull and branch is not None and upstream is not None:
        if _is_dirty(repo):
            notes.append("skipped pull: library repository has uncommitted changes")
        else:
            notes.extend(_pull(repo))
    installed = install_library_bootstrap(skills_root=root, destination=target)
    changed = False
    committed = False
    commit: str | None = None
    try:
        relative = installed.resolve().relative_to(repo)
    except ValueError:
        notes.append("launcher is outside the library repository; skipped commit")
    else:
        changed, commit, launcher_notes = _commit_launcher(
            repo, relative.as_posix()
        )
        notes.extend(launcher_notes)
        committed = commit is not None
    pushed = False
    if committed and push:
        if branch is None or upstream is None:
            notes.append("launcher committed; push skipped: no upstream branch")
        else:
            result = _git(repo, "push")
            if result.returncode == 0:
                pushed = True
            else:
                detail = (
                    result.stderr.strip()
                    or result.stdout.strip()
                    or "git push failed"
                )
                notes.append(f"could not push launcher commit: {detail}")
    return installed, LibraryRepoReport(
        path=str(root),
        is_git=True,
        branch=branch,
        upstream=upstream,
        changed=changed,
        committed=committed,
        commit=commit,
        pushed=pushed,
        notes=tuple(notes),
    )


@dataclass(frozen=True)
class SharedLedgerSyncReport:
    """Outcome of sharing local events and syncing the shared ledger via Git."""

    skills_root: str
    is_git: bool
    shared_ledger: str
    shard: str
    added_events: int
    branch: str | None = None
    upstream: str | None = None
    changed: bool = False
    committed: bool = False
    commit: str | None = None
    pulled: bool = False
    pushed: bool = False
    docs: RepoDocsReport | None = None
    docs_commit: str | None = None
    notes: tuple[str, ...] = ()


def _commit_paths(
    repo: Path,
    paths: tuple[str, ...],
    message: str,
    label: str,
) -> tuple[bool, str | None, list[str]]:
    status = _git(repo, "status", "--porcelain", "--", *paths)
    if status.returncode != 0:
        detail = status.stderr.strip() or status.stdout.strip() or "git status failed"
        return False, None, [f"could not inspect {label}: {detail}"]
    if not status.stdout.strip():
        return False, None, []
    email = _git(repo, "config", "user.email")
    name = _git(repo, "config", "user.name")
    if email.returncode != 0 or name.returncode != 0:
        return (
            True,
            None,
            [f"{label} changed; commit skipped: git user identity is not configured"],
        )
    added = _git(repo, "add", "--", *paths)
    if added.returncode != 0:
        detail = added.stderr.strip() or added.stdout.strip() or "git add failed"
        return True, None, [f"could not stage {label}: {detail}"]
    committed = _git(
        repo,
        "commit",
        "--only",
        "-m",
        message,
        "--",
        *paths,
    )
    if committed.returncode != 0:
        detail = (
            committed.stderr.strip()
            or committed.stdout.strip()
            or "git commit failed"
        )
        return True, None, [f"could not commit {label}: {detail}"]
    sha = _git(repo, "rev-parse", "HEAD")
    return True, sha.stdout.strip() or None, []


def _pull_rebase(repo: Path) -> tuple[bool, list[str]]:
    result = _git(repo, "pull", "--rebase", "--autostash")
    if result.returncode == 0:
        return True, []
    detail = result.stderr.strip() or result.stdout.strip() or "git pull failed"
    notes = [f"could not pull shared ledger: {detail}"]
    # Abort an in-progress rebase/autostash so the worktree is left intact.
    _git(repo, "rebase", "--abort")
    return False, notes


def _refresh_docs_in_repo(
    repo: Path,
    root: Path,
    shared_dir: Path,
    event_log: Path | str | None,
    notes: list[str],
) -> tuple[RepoDocsReport | None, str | None]:
    dirty = _git(
        repo, "status", "--porcelain", "--", README_RELATIVE, SVG_RELATIVE
    )
    if dirty.returncode != 0:
        detail = dirty.stderr.strip() or dirty.stdout.strip() or "git status failed"
        notes.append(f"could not inspect docs before refresh: {detail}")
        return None, None
    if dirty.stdout.strip():
        notes.append(
            "skipped doc refresh: README.md or assets/dashboard.svg has uncommitted changes"
        )
        return None, None
    try:
        docs = refresh_repo_docs(
            root, event_log=event_log, shared_ledger=shared_dir
        )
    except (LifecycleError, OSError) as exc:
        notes.append(f"could not refresh docs: {exc}")
        return None, None
    if not (docs.readme_changed or docs.svg_changed):
        return docs, None
    _, docs_commit, docs_notes = _commit_paths(
        repo,
        (README_RELATIVE, SVG_RELATIVE),
        "docs(readme): refresh usage stats and dashboard",
        "generated docs",
    )
    notes.extend(docs_notes)
    return docs, docs_commit


def sync_shared_ledger_repo(
    skills_root: Path | str | None = None,
    shared_ledger: Path | str | None = None,
    *,
    event_log: Path | str | None = None,
    pull: bool = True,
    push: bool = True,
) -> SharedLedgerSyncReport:
    """Backfill this device's shard, then commit, rebase-pull, and push it."""
    root = (
        default_skills_root()
        if skills_root is None
        else Path(skills_root).expanduser()
    )
    shared: SharedLedgerShareResult = share_events_with_shared_ledger(
        event_log,
        shared_ledger,
        skills_root=root,
    )
    shared_dir = Path(shared.shared_ledger).expanduser()
    repo = _git_repo_root(root) if root.is_dir() else None
    if repo is None:
        return SharedLedgerSyncReport(
            skills_root=str(root),
            is_git=False,
            shared_ledger=str(shared_dir),
            shard=shared.shard,
            added_events=shared.added_events,
            notes=("not a git repository; shared ledger not synced",),
        )
    branch, upstream = _branch_and_upstream(repo)
    notes: list[str] = []
    try:
        relative = shared_dir.resolve().relative_to(repo).as_posix()
    except ValueError:
        notes.append("shared ledger is outside the library repository; skipped git sync")
        return SharedLedgerSyncReport(
            skills_root=str(root),
            is_git=True,
            shared_ledger=str(shared_dir),
            shard=shared.shard,
            added_events=shared.added_events,
            branch=branch,
            upstream=upstream,
            notes=tuple(notes),
        )
    changed, commit, commit_notes = _commit_paths(
        repo,
        (relative,),
        "chore(ledger): sync shared lifecycle ledger",
        "shared ledger",
    )
    committed_flag = commit is not None
    notes.extend(commit_notes)
    pulled = False
    pushed = False
    can_continue = True
    if branch is not None and upstream is not None and pull:
        pulled, pull_notes = _pull_rebase(repo)
        notes.extend(pull_notes)
        can_continue = pulled
    docs: RepoDocsReport | None = None
    docs_commit: str | None = None
    if can_continue:
        docs, docs_commit = _refresh_docs_in_repo(
            repo, root, shared_dir, event_log, notes
        )
    if branch is None or upstream is None:
        if committed_flag:
            notes.append("shared ledger committed; push skipped: no upstream branch")
        return SharedLedgerSyncReport(
            skills_root=str(root),
            is_git=True,
            shared_ledger=str(shared_dir),
            shard=shared.shard,
            added_events=shared.added_events,
            branch=branch,
            upstream=upstream,
            changed=changed,
            committed=committed_flag,
            commit=commit,
            pulled=pulled,
            docs=docs,
            docs_commit=docs_commit,
            notes=tuple(notes),
        )
    can_push = can_continue
    if push and can_push:
        ahead = _git(repo, "rev-list", "--count", f"{upstream}..HEAD")
        pending = (
            int(ahead.stdout.strip())
            if ahead.returncode == 0 and ahead.stdout.strip()
            else 0
        )
        if pending > 0:
            result = _git(repo, "push")
            if result.returncode == 0:
                pushed = True
            else:
                detail = (
                    result.stderr.strip()
                    or result.stdout.strip()
                    or "git push failed"
                )
                notes.append(f"could not push shared ledger: {detail}")
    return SharedLedgerSyncReport(
        skills_root=str(root),
        is_git=True,
        shared_ledger=str(shared_dir),
        shard=shared.shard,
        added_events=shared.added_events,
        branch=branch,
        upstream=upstream,
        changed=changed,
        committed=committed_flag,
        commit=commit,
        pulled=pulled,
        pushed=pushed,
        docs=docs,
        docs_commit=docs_commit,
        notes=tuple(notes),
    )
