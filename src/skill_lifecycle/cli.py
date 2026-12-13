"""Command-line interface for the skill lifecycle platform."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError

from skill_lifecycle.domain.errors import LifecycleError
from skill_lifecycle.domain.revision import (
    ApprovalDecision,
    AssetKind,
    ValidationOutcome,
)
from skill_lifecycle.service import (
    SkillNotFoundError,
    SkillService,
    SkillServiceError,
)
from skill_lifecycle.spec.bundle import parse_skill_bundle
from skill_lifecycle.spec.filesystem import load_skill_directory
from skill_lifecycle.storage.git import GitContentStore
from skill_lifecycle.storage.sqlite import SqliteMetadataRegistry

_DEFAULT_REPO = Path(".skill-lifecycle/repo")
_DEFAULT_DATABASE = Path(".skill-lifecycle/registry.db")


@contextmanager
def _open_service(repo: Path, database: Path) -> Iterator[SkillService]:
    database.parent.mkdir(parents=True, exist_ok=True)
    store = GitContentStore(repo)
    store.init()
    registry = SqliteMetadataRegistry(database)
    try:
        yield SkillService(store, registry)
    finally:
        registry.close()


@contextmanager
def _open_registry(database: Path) -> Iterator[SqliteMetadataRegistry]:
    database.parent.mkdir(parents=True, exist_ok=True)
    registry = SqliteMetadataRegistry(database)
    try:
        yield registry
    finally:
        registry.close()


def _validate(args: argparse.Namespace) -> int:
    result = parse_skill_bundle(load_skill_directory(args.skill_dir))
    if not result.report.is_valid:
        print(result.report.format(), file=sys.stderr)
        return 1
    skill = result.require_skill()
    print(f"valid: {skill.directory} ({skill.name})")
    return 0


def _import(args: argparse.Namespace) -> int:
    files = load_skill_directory(args.skill_dir)
    parsed = parse_skill_bundle(files).require_skill()
    approval = None
    if args.approve:
        if not args.reviewer:
            raise SkillServiceError("--reviewer is required with --approve")
        approval = ApprovalDecision(
            asset_kind=AssetKind.SKILL,
            asset_name=parsed.name,
            version=args.version,
            replay=ValidationOutcome.PASSED,
            approval=ValidationOutcome.PASSED,
            reviewer=args.reviewer,
            decided_at=datetime.now(UTC),
            rationale=args.reason,
        )
    with _open_service(args.repo, args.database) as service:
        result = service.import_skill(
            files,
            version=args.version,
            message=args.message,
            approval=approval,
            proposed_by=args.proposed_by,
        )
    print(
        f"{result.status}: {result.record.name}@{args.version} "
        f"({result.content_ref.commit_sha[:12]})"
    )
    current = result.record.release.current
    if current is not None:
        print(f"current: {current.version}")
    return 0


def _list(args: argparse.Namespace) -> int:
    with _open_registry(args.database) as registry:
        records = registry.list_skills()
    if not records:
        print("no skills registered")
        return 0
    for record in records:
        current = (
            record.release.current.version
            if record.release.current is not None
            else "-"
        )
        pending = ",".join(item.version for item in record.candidates) or "-"
        print(f"{record.name}\t{current}\tpending:{pending}\t{record.description}")
    return 0


def _show(args: argparse.Namespace) -> int:
    with _open_registry(args.database) as registry:
        record = registry.get_skill(args.name)
    if record is None:
        raise SkillNotFoundError(f"skill {args.name!r} is not registered")
    print(record.model_dump_json(indent=2))
    return 0


def _rollback(args: argparse.Namespace) -> int:
    with _open_service(args.repo, args.database) as service:
        record = service.rollback_skill(
            args.name,
            args.to,
            reviewer=args.reviewer,
            reason=args.reason,
        )
    current = record.release.current
    current_version = current.version if current is not None else "-"
    print(
        f"rolled back: {record.name} -> {args.to} "
        f"(current {current_version}; rollbacks {len(record.release.rollbacks)})"
    )
    return 0


def _approve(args: argparse.Namespace) -> int:
    verdict = (
        ValidationOutcome.FAILED if args.reject else ValidationOutcome.PASSED
    )
    with _open_service(args.repo, args.database) as service:
        record = service.decide_skill(
            args.name,
            args.version,
            reviewer=args.reviewer,
            approval=verdict,
            rationale=args.reason,
        )
    current = record.release.current
    status = (
        "promoted"
        if current is not None and current.version == args.version
        else "rejected"
    )
    print(f"{status}: {record.name}@{args.version}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="skill-lifecycle",
        description="Manage versioned Agent Skills and Workflows.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate = subparsers.add_parser("validate", help="validate a skill directory")
    validate.add_argument("skill_dir", type=Path)
    validate.set_defaults(handler=_validate)

    import_parser = subparsers.add_parser("import", help="import a skill revision")
    import_parser.add_argument("skill_dir", type=Path)
    import_parser.add_argument("--version", required=True)
    import_parser.add_argument("--repo", type=Path, default=_DEFAULT_REPO)
    import_parser.add_argument("--database", type=Path, default=_DEFAULT_DATABASE)
    import_parser.add_argument("--message")
    import_parser.add_argument("--proposed-by", default="human")
    import_parser.add_argument("--approve", action="store_true")
    import_parser.add_argument("--reviewer")
    import_parser.add_argument("--reason")
    import_parser.set_defaults(handler=_import)

    list_parser = subparsers.add_parser("list", help="list registered skills")
    list_parser.add_argument("--database", type=Path, default=_DEFAULT_DATABASE)
    list_parser.set_defaults(handler=_list)

    show = subparsers.add_parser("show", help="print one skill record as JSON")
    show.add_argument("name")
    show.add_argument("--database", type=Path, default=_DEFAULT_DATABASE)
    show.set_defaults(handler=_show)

    rollback = subparsers.add_parser(
        "rollback", help="move the release pointer to an older version"
    )
    rollback.add_argument("name")
    rollback.add_argument("--to", required=True)
    rollback.add_argument("--reviewer", required=True)
    rollback.add_argument("--reason")
    rollback.add_argument("--repo", type=Path, default=_DEFAULT_REPO)
    rollback.add_argument("--database", type=Path, default=_DEFAULT_DATABASE)
    rollback.set_defaults(handler=_rollback)

    approve = subparsers.add_parser("approve", help="decide a pending candidate")
    approve.add_argument("name")
    approve.add_argument("version")
    approve.add_argument("--reviewer", required=True)
    approve.add_argument("--reject", action="store_true")
    approve.add_argument("--reason")
    approve.add_argument("--repo", type=Path, default=_DEFAULT_REPO)
    approve.add_argument("--database", type=Path, default=_DEFAULT_DATABASE)
    approve.set_defaults(handler=_approve)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except (LifecycleError, ValidationError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
