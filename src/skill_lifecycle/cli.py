"""Command-line interface for the skill lifecycle platform."""

from __future__ import annotations

import argparse
import json
import shlex
import sqlite3
import sys
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError

from skill_lifecycle.analytics.errors import AnalyticsError
from skill_lifecycle.analytics.ingest import ingest_directory
from skill_lifecycle.analytics.report import build_analysis, write_report
from skill_lifecycle.analytics.store import AnalysisStore, plan_migration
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
from skill_lifecycle.execution.records import validate_run_id, write_case_records
from skill_lifecycle.execution.tasksets import load_task_set
from skill_lifecycle.execution.upgrade import (
    ExecutionError,
    UpgradePlan,
    UpgradeRunner,
)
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
_DEFAULT_ANALYSIS_DATABASE = Path(".skill-lifecycle/analysis.db")
_DEFAULT_REPORT_DIR = Path(".skill-lifecycle/report")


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
    run_id = args.run_id
    if args.records_dir is not None:
        if run_id is None:
            run_id = (
                datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
                + "-"
                + uuid.uuid4().hex[:8]
            )
        try:
            validate_run_id(run_id)
        except ValueError as exc:
            raise ExecutionError(str(exc)) from exc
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
        run_id=run_id,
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
    if args.records_dir is not None and run_id is not None:
        run_dir = write_case_records(
            result.case_records, args.records_dir, run_id=run_id
        )
        print(f"records written: {run_dir}")
    return 0


def _ingest(args: argparse.Namespace) -> int:
    if getattr(args, "dry_run", False):
        return _migration_dry_run(args.database)
    input_dir = args.input_dir_option or args.input_dir
    if input_dir is None:
        raise AnalyticsError("ingest requires an input directory")
    with AnalysisStore(args.database) as store:
        result = ingest_directory(
            input_dir, store, batch_id=args.batch_id
        )
    if args.json:
        print(json.dumps(result.as_dict(), indent=2, sort_keys=True))
        if args.fail_on_new_quarantine and result.new_anomaly_records:
            print(
                f"quality gate: {result.new_anomaly_records} new quarantine/"
                "conflict records",
                file=sys.stderr,
            )
            return 2
        return 0

    cases = result.case_records
    summaries = result.summary_runs
    print(f"batch: {result.batch_id}")
    print(
        "case records: "
        f"total={cases.total} accepted={cases.accepted} "
        f"quarantined={cases.quarantined} conflicts={cases.conflicts} "
        f"skipped={cases.skipped}"
    )
    print(
        "conservation: "
        f"{cases.accepted}+{cases.quarantined}+{cases.conflicts}+"
        f"{cases.skipped}={cases.total} "
        f"({'ok' if cases.conserved else 'FAILED'})"
    )
    print(
        "summary runs: "
        f"total={summaries.total} accepted={summaries.accepted} "
        f"quarantined={summaries.quarantined} conflicts={summaries.conflicts} "
        f"skipped={summaries.skipped}"
    )
    print(
        f"files: scanned={result.files_scanned} "
        f"skipped_unchanged={result.files_skipped} "
        f"current_group_issues={result.group_issues}"
    )
    if args.fail_on_new_quarantine and result.new_anomaly_records:
        print(
            f"quality gate: {result.new_anomaly_records} new quarantine/"
            "conflict records",
            file=sys.stderr,
        )
        return 2
    return 0


def _migration_dry_run(database: Path | str, *, as_json: bool = False) -> int:
    plan = plan_migration(database)
    if as_json:
        print(json.dumps(plan, indent=2, sort_keys=True))
        return 0
    print(f"database: {plan['database']}")
    print(
        f"current: {plan['current_label']} "
        f"(version {plan['current_version']})"
    )
    print(f"target_version: {plan['target_version']}")
    print(f"backup_required: {str(plan['backup_required']).lower()}")
    changes = plan["changes"]
    if isinstance(changes, list) and changes:
        print("changes:")
        for change in changes:
            print(f" - {change}")
    else:
        print("changes: none")
    print("dry-run: no schema changes written")
    return 0


def _migrate(args: argparse.Namespace) -> int:
    database = args.database
    if args.dry_run:
        return _migration_dry_run(database, as_json=args.json)
    with AnalysisStore(database) as store:
        version = store.schema_version
        backup = store.last_backup_path
    print(f"analysis schema version: {version}")
    print(f"backup: {backup if backup is not None else 'not required'}")
    return 0


def _quarantine_list(args: argparse.Namespace) -> int:
    database = args.database_option or args.database_path or _DEFAULT_ANALYSIS_DATABASE
    if not Path(database).exists():
        raise AnalyticsError(f"analysis database {database} does not exist")
    if args.limit < 0:
        raise AnalyticsError("--limit must be non-negative")
    with AnalysisStore(database) as store:
        rows = store.query_quarantine(
            reason_codes=tuple(args.reason_codes) if args.reason_codes else None,
            source_file=args.source_file,
        )
    samples = rows[: args.limit]
    filters = {
        "reason_codes": args.reason_codes or [],
        "source_file": args.source_file,
    }
    if args.json:
        print(
            json.dumps(
                {
                    "matching_rows": len(rows),
                    "returned_samples": len(samples),
                    "filters": filters,
                    "samples": [asdict(row) for row in samples],
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    print(
        f"matching_rows={len(rows)} returned_samples={len(samples)} "
        f"reason_codes={','.join(args.reason_codes or []) or '*'} "
        f"source_file={args.source_file or '*'}"
    )
    for row in samples:
        print(
            f"{row.source_path}:{row.line_number}\t{row.category}\t"
            f"{row.reason_code}\t{row.detail}"
        )
    if not rows:
        print("no matching quarantine rows")
    return 0


def _report(args: argparse.Namespace) -> int:
    return _run_report(args)


def _compare(args: argparse.Namespace) -> int:
    return _run_report(args)


def _run_report(args: argparse.Namespace) -> int:
    database = args.database_option or args.database_path or _DEFAULT_ANALYSIS_DATABASE
    if getattr(args, "dry_run", False):
        return _migration_dry_run(database)
    if str(database) != ":memory:" and not Path(database).exists():
        raise AnalyticsError(f"analysis database {database} does not exist")
    if args.bootstrap_samples <= 0:
        raise AnalyticsError("--bootstrap must be a positive integer")
    if args.cost_threshold_pct < 0:
        raise AnalyticsError("--cost-threshold-pct must be non-negative")

    with AnalysisStore(database) as store:
        analysis = build_analysis(
            store,
            bootstrap_samples=args.bootstrap_samples,
            seed=args.seed,
            cost_threshold_pct=args.cost_threshold_pct,
            sensitivity_samples=args.sensitivity_samples,
        )
        outcome = write_report(
            analysis,
            args.output_dir,
            seed=args.seed,
            bootstrap_samples=args.bootstrap_samples,
            cost_threshold_pct=args.cost_threshold_pct,
            generated_at=args.generated_at,
        )
    print(f"report written: {outcome.output_dir / 'report.md'}")
    print(
        f"groups={outcome.groups} lift_rows={outcome.lift_rows} "
        f"comparisons={outcome.comparisons} mismatches={outcome.mismatches} "
        f"model_comparisons={outcome.model_comparisons} "
        f"quarantine_rows={outcome.quarantine_rows} "
        f"seed={args.seed} bootstrap={args.bootstrap_samples}"
    )
    if args.strict_quality and outcome.mismatches:
        print(
            f"strict quality check failed: {outcome.mismatches} summary mismatches",
            file=sys.stderr,
        )
        return 1
    return 0


def _add_report_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("database_path", type=Path, nargs="?")
    parser.add_argument(
        "--database",
        "--db",
        "--db-path",
        "--database-path",
        "--input-db",
        dest="database_option",
        type=Path,
    )
    parser.add_argument(
        "--output-dir",
        "--out-dir",
        "--out",
        "--output",
        dest="output_dir",
        type=Path,
        default=_DEFAULT_REPORT_DIR,
    )
    parser.add_argument(
        "--bootstrap",
        "--bootstrap-samples",
        "--iterations",
        dest="bootstrap_samples",
        type=int,
        default=10_000,
    )
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument(
        "--sensitivity-bootstrap",
        dest="sensitivity_samples",
        type=int,
        help=(
            "bootstrap replicates per omitted task set for sensitivity "
            "(default: min(1000, --bootstrap))"
        ),
    )
    parser.add_argument(
        "--cost-threshold-pct",
        "--max-cost-increase-pct",
        dest="cost_threshold_pct",
        type=float,
        default=25.0,
        help="acceptable increase in cost per successful task (default: 25)",
    )
    parser.add_argument(
        "--strict-quality",
        action="store_true",
        help="return exit code 1 when any summary metric mismatch is found",
    )
    parser.add_argument(
        "--generated-at",
        help="fixed ISO timestamp for manifest reproducibility testing",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print pending schema migration changes without writing or reporting",
    )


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
    evaluate.add_argument(
        "--records-dir",
        type=Path,
        help="write per-configuration case JSONL under <DIR>/<RUN_ID>/",
    )
    evaluate.add_argument(
        "--run-id",
        help="run directory name for --records-dir (default: UTC timestamp + random suffix)",
    )
    evaluate.set_defaults(handler=_evaluate)

    ingest = subparsers.add_parser(
        "ingest",
        help="ingest evaluate summaries and case JSONL into an analysis SQLite DB",
    )
    ingest.add_argument("input_dir", type=Path, nargs="?")
    ingest.add_argument(
        "--input-dir", "--input", dest="input_dir_option", type=Path
    )
    ingest.add_argument(
        "--database",
        "--db",
        "--db-path",
        "--database-path",
        dest="database",
        type=Path,
        default=_DEFAULT_ANALYSIS_DATABASE,
    )
    ingest.add_argument("--batch-id")
    ingest.add_argument("--json", action="store_true", help="print the summary as JSON")
    ingest.add_argument(
        "--fail-on-new-quarantine",
        action="store_true",
        help="exit 2 when this batch adds quarantine or conflict records",
    )
    ingest.add_argument(
        "--dry-run",
        action="store_true",
        help="print pending schema migration changes without ingesting",
    )
    ingest.set_defaults(handler=_ingest)

    report = subparsers.add_parser(
        "report",
        aliases=["analyze"],
        help="recompute metrics and write Markdown/CSV lift analysis",
    )
    _add_report_arguments(report)
    report.set_defaults(handler=_report)

    compare = subparsers.add_parser(
        "compare",
        help="write pairwise model quality/cost/p95 comparisons to report and CSV",
    )
    _add_report_arguments(compare)
    compare.set_defaults(handler=_compare)

    quarantine = subparsers.add_parser(
        "quarantine", help="inspect isolated evaluation records"
    )
    quarantine_sub = quarantine.add_subparsers(
        dest="quarantine_command", required=True
    )
    quarantine_list = quarantine_sub.add_parser(
        "list", help="list quarantine/conflict issues with filters"
    )
    quarantine_list.add_argument("database_path", type=Path, nargs="?")
    quarantine_list.add_argument(
        "--database",
        "--db",
        "--db-path",
        dest="database_option",
        type=Path,
    )
    quarantine_list.add_argument(
        "--reason-code",
        "--reason",
        dest="reason_codes",
        action="append",
        help="filter by exact reason code; repeat for multiple codes",
    )
    quarantine_list.add_argument(
        "--source-file",
        "--source",
        dest="source_file",
        help="filter by substring of the recorded source file path",
    )
    quarantine_list.add_argument("--limit", type=int, default=20)
    quarantine_list.add_argument("--json", action="store_true")
    quarantine_list.set_defaults(handler=_quarantine_list)

    migrate = subparsers.add_parser(
        "migrate", help="inspect or apply analysis schema migrations"
    )
    migrate.add_argument(
        "--database",
        "--db",
        "--db-path",
        dest="database",
        type=Path,
        default=_DEFAULT_ANALYSIS_DATABASE,
    )
    migrate.add_argument("--dry-run", action="store_true")
    migrate.add_argument("--json", action="store_true")
    migrate.set_defaults(handler=_migrate)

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
    except (LifecycleError, ValidationError, OSError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
