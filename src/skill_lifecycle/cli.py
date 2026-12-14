"""Command-line interface for the skill lifecycle platform."""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError

from skill_lifecycle.domain.errors import LifecycleError
from skill_lifecycle.domain.evaluation import RunConfig
from skill_lifecycle.domain.model import ModelProfile
from skill_lifecycle.domain.operation import MergePlan, OperationKind, SplitPlan
from skill_lifecycle.domain.resolver import AdapterPolicy
from skill_lifecycle.domain.revision import (
    ApprovalDecision,
    AssetKind,
    ValidationOutcome,
)
from skill_lifecycle.domain.workflow import WorkflowDefinition
from skill_lifecycle.execution.harness import SubprocessHarness
from skill_lifecycle.execution.tasksets import load_task_set
from skill_lifecycle.execution.upgrade import UpgradePlan, UpgradeRunner
from skill_lifecycle.merge import MergeService
from skill_lifecycle.service import (
    SkillNotFoundError,
    SkillService,
    SkillServiceError,
)
from skill_lifecycle.spec.bundle import build_skill_definition, parse_skill_bundle
from skill_lifecycle.spec.filesystem import load_skill_directory
from skill_lifecycle.storage.git import GitContentStore
from skill_lifecycle.storage.records import RecordStatus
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
def _open_merge(repo: Path, database: Path) -> Iterator[MergeService]:
    database.parent.mkdir(parents=True, exist_ok=True)
    store = GitContentStore(repo)
    store.init()
    registry = SqliteMetadataRegistry(database)
    try:
        yield MergeService(store, registry)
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
    if not args.all:
        records = tuple(
            record for record in records if record.status is RecordStatus.ACTIVE
        )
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
        print(
            f"{record.name}\t{current}\tpending:{pending}\t"
            f"{record.status.value}\t{record.description}"
        )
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


def _load_plan(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _merge(args: argparse.Namespace) -> int:
    plan = MergePlan.model_validate_json(_load_plan(args.plan))
    with _open_merge(args.repo, args.database) as merge:
        if plan.operation is OperationKind.DEDUPLICATE:
            if not args.approve or not args.reviewer:
                raise SkillServiceError(
                    "deduplicate requires --approve and --reviewer"
                )
            outcome = merge.merge(plan, reviewer=args.reviewer)
        else:
            if not (
                args.result_dir
                and args.version
                and args.approve
                and args.reviewer
            ):
                raise SkillServiceError(
                    f"{plan.operation.value} requires --result-dir, --version, "
                    "--approve, and --reviewer"
                )
            decision = ApprovalDecision(
                asset_kind=AssetKind.SKILL,
                asset_name=plan.result_name,
                version=args.version,
                replay=ValidationOutcome.PASSED,
                approval=ValidationOutcome.PASSED,
                reviewer=args.reviewer,
                decided_at=datetime.now(UTC),
                rationale=args.reason,
            )
            outcome = merge.merge(
                plan,
                version=args.version,
                files=load_skill_directory(args.result_dir),
                decision=decision,
            )
    print(f"{outcome.status}: {plan.operation.value} -> {plan.result_name}")
    if outcome.retired:
        print(f"retired: {', '.join(outcome.retired)}")
    if outcome.record is not None and outcome.record.release.current is not None:
        print(f"current: {outcome.record.release.current.version}")
    return 0


def _pairs(specs: Sequence[str] | None, flag: str) -> dict[str, str]:
    pairs: dict[str, str] = {}
    for spec in specs or ():
        name, separator, value = spec.partition("=")
        if not separator or not name or not value:
            raise SkillServiceError(f"{flag} expects NAME=VALUE, got {spec!r}")
        if name in pairs:
            raise SkillServiceError(f"{flag} repeats {name!r}")
        pairs[name] = value
    return pairs


def _split(args: argparse.Namespace) -> int:
    plan = SplitPlan.model_validate_json(_load_plan(args.plan))
    result_dirs = _pairs(args.result, "--result")
    versions = _pairs(args.version, "--version")
    bundles = {
        name: load_skill_directory(Path(directory))
        for name, directory in result_dirs.items()
    }
    decisions = None
    if args.approve:
        if not args.reviewer:
            raise SkillServiceError("--approve requires --reviewer")
        decisions = {
            name: ApprovalDecision(
                asset_kind=AssetKind.SKILL,
                asset_name=name,
                version=versions[name],
                replay=ValidationOutcome.PASSED,
                approval=ValidationOutcome.PASSED,
                reviewer=args.reviewer,
                decided_at=datetime.now(UTC),
                rationale=args.reason,
            )
            for name in plan.results
            if name in versions
        }
    with _open_merge(args.repo, args.database) as merge:
        outcome = merge.split(
            plan, bundles=bundles, versions=versions, decisions=decisions
        )
    for name, result in outcome.results.items():
        print(f"{result.status}: {name}@{versions[name]}")
    return 0


def _evaluate(args: argparse.Namespace) -> int:
    skill = parse_skill_bundle(
        load_skill_directory(args.skill_dir)
    ).require_skill()
    old_model = ModelProfile.model_validate_json(
        args.old_model.read_text(encoding="utf-8")
    )
    new_model = ModelProfile.model_validate_json(
        args.new_model.read_text(encoding="utf-8")
    )
    workflow = (
        None
        if args.workflow is None
        else WorkflowDefinition.model_validate_json(
            args.workflow.read_text(encoding="utf-8")
        )
    )
    harness = SubprocessHarness(
        shlex.split(args.harness_command),
        harness_id=args.harness_id,
        timeout_seconds=args.timeout,
        working_directory=args.harness_cwd,
    )
    plan = UpgradePlan(
        old_model=old_model,
        new_model=new_model,
        legacy_instructions=(
            skill.document.body
            if args.legacy_file is None
            else args.legacy_file.read_text(encoding="utf-8")
        ),
        skill=build_skill_definition(skill),
        skill_version=args.version,
        task_set=load_task_set(args.task_set, evaluator_id=args.evaluator),
        artifact_prefix=args.artifact_prefix,
        workflow=workflow,
        workflow_version=args.workflow_version,
        policy=AdapterPolicy(args.adapter_policy),
        workdir=args.harness_cwd,
    )
    result = UpgradeRunner(harness).run(plan)
    comparison = result.comparison

    print(
        "config\tquality\tsuccess\tcost_usd\tp95_ms\ttool_calls\t"
        "human\tsafety\tlift"
    )
    undefined = frozenset(
        {RunConfig.OLD_MODEL_OLD_SKILL, RunConfig.NEW_NO_SKILL}
    )
    for run in comparison.runs:
        metrics = run.metrics
        lift = (
            "-"
            if run.config in undefined
            else f"{comparison.skill_lift(run.config):+.3f}"
        )
        print(
            f"{run.config.value}\t{metrics.quality:.3f}\t"
            f"{metrics.success_rate:.3f}\t{metrics.cost_usd:.3f}\t"
            f"{metrics.latency_p95_ms}\t{metrics.tool_calls}\t"
            f"{metrics.human_interventions}\t{metrics.safety_violations}\t{lift}"
        )
    if args.output is not None:
        payload = {
            "comparison": comparison.model_dump(mode="json"),
            "traces": {
                config.value: list(refs)
                for config, refs in result.traces.items()
            },
        }
        args.output.write_text(
            json.dumps(payload, indent=2), encoding="utf-8"
        )
        print(f"written: {args.output}")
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
    list_parser.add_argument(
        "--all", action="store_true", help="include retired skills"
    )
    list_parser.set_defaults(handler=_list)

    merge_parser = subparsers.add_parser(
        "merge", help="execute a deduplicate/consolidate/compose plan"
    )
    merge_parser.add_argument("--plan", type=Path, required=True)
    merge_parser.add_argument("--result-dir", type=Path)
    merge_parser.add_argument("--version")
    merge_parser.add_argument("--approve", action="store_true")
    merge_parser.add_argument("--reviewer")
    merge_parser.add_argument("--reason")
    merge_parser.add_argument("--repo", type=Path, default=_DEFAULT_REPO)
    merge_parser.add_argument("--database", type=Path, default=_DEFAULT_DATABASE)
    merge_parser.set_defaults(handler=_merge)

    split_parser = subparsers.add_parser(
        "split", help="publish one skill per split result"
    )
    split_parser.add_argument("--plan", type=Path, required=True)
    split_parser.add_argument(
        "--result", action="append", metavar="NAME=DIR", required=True
    )
    split_parser.add_argument("--version", action="append", metavar="NAME=VERSION")
    split_parser.add_argument("--approve", action="store_true")
    split_parser.add_argument("--reviewer")
    split_parser.add_argument("--reason")
    split_parser.add_argument("--repo", type=Path, default=_DEFAULT_REPO)
    split_parser.add_argument("--database", type=Path, default=_DEFAULT_DATABASE)
    split_parser.set_defaults(handler=_split)

    evaluate = subparsers.add_parser(
        "evaluate", help="run the six-configuration upgrade comparison"
    )
    evaluate.add_argument("--skill-dir", type=Path, required=True)
    evaluate.add_argument("--task-set", type=Path, required=True)
    evaluate.add_argument("--old-model", type=Path, required=True)
    evaluate.add_argument("--new-model", type=Path, required=True)
    evaluate.add_argument("--version", required=True)
    evaluate.add_argument(
        "--legacy-file",
        type=Path,
        help="monolithic old-skill instructions; defaults to the SKILL.md body",
    )
    evaluate.add_argument("--artifact-prefix", required=True)
    evaluate.add_argument("--harness-command", required=True)
    evaluate.add_argument("--harness-id")
    evaluate.add_argument("--harness-cwd", type=Path)
    evaluate.add_argument("--timeout", type=float, default=600)
    evaluate.add_argument("--workflow", type=Path)
    evaluate.add_argument("--workflow-version")
    evaluate.add_argument("--evaluator")
    evaluate.add_argument(
        "--adapter-policy",
        choices=[policy.value for policy in AdapterPolicy],
        default=AdapterPolicy.REQUIRE.value,
    )
    evaluate.add_argument("--output", type=Path)
    evaluate.set_defaults(handler=_evaluate)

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
