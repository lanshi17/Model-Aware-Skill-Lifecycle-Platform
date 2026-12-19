"""CLI commands for AgentOpt components, runtimes, and evolution experiments."""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

from skill_registry.agentopt import (
    AgentOptComponent,
    AgentOptError,
    EvalOptOptimizer,
    Resource2SkillGenerator,
    SkillLensAnalyzer,
    SkillOptOptimizer,
    SkillOptSleepOptimizer,
    component_specs,
)
from skill_registry.automation import (
    AutomationEngine,
    AutomationPolicy,
    AutomationReport,
    run_watch_loop,
)
from skill_registry.domain.errors import LifecycleError
from skill_registry.domain.model import ModelProfile
from skill_registry.domain.revision import AssetKind, ValidationOutcome
from skill_registry.events import default_skills_root
from skill_registry.evolution import (
    EvolutionError,
    EvolutionExperiment,
    EvolutionOrchestrator,
    ExperimentStatus,
)
from skill_registry.execution.models import TaskSet
from skill_registry.execution.tasksets import load_task_set
from skill_registry.optimization import OptimizationError, OptimizationProposal
from skill_registry.runtimes import builtin_runtimes, runtime_by_id
from skill_registry.storage.experiments import SqliteExperimentStore
from skill_registry.storage.git import GitContentStore
from skill_registry.storage.sqlite import SqliteMetadataRegistry
from skill_registry.timers import install_automation_service
from skill_registry.usage import SkillUsageStats, build_usage_report

_DEFAULT_REPO = Path(".skill-registry/repo")
_DEFAULT_DATABASE = Path(".skill-registry/registry.db")
_DEFAULT_EXPERIMENTS_DB = Path(".skill-registry/experiments.db")


def _add_storage_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repo", type=Path, default=_DEFAULT_REPO)
    parser.add_argument("--database", type=Path, default=_DEFAULT_DATABASE)
    parser.add_argument(
        "--experiments-db",
        type=Path,
        default=_DEFAULT_EXPERIMENTS_DB,
        help="Evolution Orchestrator experiment SQLite database",
    )


def _add_execution_ledger_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--skills-root", type=Path)
    parser.add_argument("--event-log", type=Path)
    parser.add_argument("--shared-ledger", type=Path)


def _pairs(specs: Sequence[str] | None, flag: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for spec in specs or ():
        name, sep, value = spec.partition("=")
        if not sep or not name.strip():
            raise LifecycleError(f"{flag} must be NAME=VALUE, got {spec!r}")
        result[name] = value
    return result


def _load_json_object(path: Path, label: str) -> dict[str, Any]:
    try:
        payload: Any = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise LifecycleError(f"{label} file {path} is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise LifecycleError(f"{label} file {path} must contain a JSON object")
    return payload


def _parse_model(path: Path) -> ModelProfile:
    return ModelProfile.model_validate_json(path.read_text(encoding="utf-8"))


def _parse_task_set(path: Path) -> TaskSet:
    return load_task_set(path)


def _parse_feedback(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {}
    return _load_json_object(path, "feedback")


def _usage_stats(args: argparse.Namespace) -> SkillUsageStats | None:
    if args.kind != "skill" or args.no_usage:
        return None
    report = build_usage_report(
        skills_root=args.skills_root,
        event_log=args.event_log,
        shared_ledger=args.shared_ledger,
    )
    return next(
        (item for item in report.skills if item.skill == args.name),
        None,
    )


@contextmanager
def _open_evolution(
    args: argparse.Namespace,
) -> Iterator[EvolutionOrchestrator]:
    args.database.parent.mkdir(parents=True, exist_ok=True)
    store = GitContentStore(args.repo)
    store.init()
    registry = SqliteMetadataRegistry(args.database)
    try:
        args.experiments_db.parent.mkdir(parents=True, exist_ok=True)
        with SqliteExperimentStore(args.experiments_db) as experiments:
            yield EvolutionOrchestrator(store, registry, experiments)
    finally:
        registry.close()


def _print_experiment(
    experiment: EvolutionExperiment, *, as_json: bool
) -> None:
    if as_json:
        print(
            json.dumps(
                experiment.model_dump(mode="json"),
                indent=2,
                sort_keys=True,
            )
        )
        return
    print(
        f"{experiment.experiment_id}\t{experiment.component.value}\t"
        f"{experiment.status.value}\t{experiment.summary}"
    )


def _write_experiment_output(
    path: Path | None, experiment: EvolutionExperiment
) -> None:
    if path is not None:
        path.write_text(
            experiment.model_dump_json(indent=2), encoding="utf-8"
        )


def _experiment_exit_code(experiment: EvolutionExperiment) -> int:
    return 1 if experiment.status is ExperimentStatus.FAILED else 0


def _evolution_optimize(args: argparse.Namespace) -> int:
    component = AgentOptComponent(args.component)
    parsed_command = shlex.split(args.optimizer_command)
    if component is AgentOptComponent.SKILL_OPT:
        optimizer: SkillOptOptimizer | SkillOptSleepOptimizer = (
            SkillOptOptimizer(
                parsed_command,
                optimizer_id=args.optimizer_id or "skill-opt",
                timeout_seconds=args.timeout,
                working_directory=args.optimizer_cwd,
            )
        )
    else:
        optimizer = SkillOptSleepOptimizer(
            parsed_command,
            optimizer_id=args.optimizer_id or "skillopt-sleep",
            timeout_seconds=args.timeout,
            working_directory=args.optimizer_cwd,
        )
    with _open_evolution(args) as orchestrator:
        if args.kind == "skill":
            experiment = orchestrator.optimize_skill(
                args.name,
                optimizer,
                component=component,
                version=args.version,
                target_model=None
                if args.target_model is None
                else _parse_model(args.target_model),
                task_set=None
                if args.task_set is None
                else _parse_task_set(args.task_set),
                usage=_usage_stats(args),
                feedback=_parse_feedback(args.feedback),
                metadata=_pairs(args.metadata, "--metadata"),
            )
        elif args.kind == "prompt":
            experiment = orchestrator.optimize_prompt(
                args.name,
                optimizer,
                component=component,
                version=args.version,
                target_model=None
                if args.target_model is None
                else _parse_model(args.target_model),
                task_set=None
                if args.task_set is None
                else _parse_task_set(args.task_set),
                feedback=_parse_feedback(args.feedback),
                metadata=_pairs(args.metadata, "--metadata"),
            )
        else:
            experiment = orchestrator.optimize_workflow(
                args.name,
                optimizer,
                component=component,
                version=args.version,
                target_model=None
                if args.target_model is None
                else _parse_model(args.target_model),
                task_set=None
                if args.task_set is None
                else _parse_task_set(args.task_set),
                feedback=_parse_feedback(args.feedback),
                metadata=_pairs(args.metadata, "--metadata"),
            )
    _write_experiment_output(args.output, experiment)
    _print_experiment(experiment, as_json=args.json)
    return _experiment_exit_code(experiment)


_IGNORED_DIRECTORIES = frozenset({".git", "__pycache__", ".dsh-pi"})


def _decoded_text_files(
    directory: Path, *, asset_kind: AssetKind, name: str
) -> dict[str, str]:
    base = directory.resolve()
    if not base.is_dir():
        raise OptimizationError(f"proposal files directory not found: {directory}")
    files: dict[str, str] = {}
    for path in sorted(base.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(base).as_posix()
        parts = relative.split("/")
        if any(part in _IGNORED_DIRECTORIES for part in parts[:-1]):
            continue
        if parts[-1] in {".DS_Store", "Thumbs.db"} or path.suffix == ".pyc":
            continue
        try:
            files[f"{asset_kind.directory}/{name}/{relative}"] = (
                path.read_text(encoding="utf-8")
            )
        except UnicodeDecodeError as exc:
            raise OptimizationError(
                f"proposal file {relative!r} is not valid UTF-8 text"
            ) from exc
    if not files:
        raise OptimizationError(
            f"proposal files directory {directory} contains no files"
        )
    return files


def _next_patch_version(base: str) -> str:
    core = base.split("+", 1)[0].split("-", 1)[0]
    major, minor, patch = (int(part) for part in core.split("."))
    return f"{major}.{minor}.{patch + 1}"


def _evolution_stage(args: argparse.Namespace) -> int:
    kind = AssetKind(args.kind)
    files = _decoded_text_files(
        args.files_dir, asset_kind=kind, name=args.name
    )
    with _open_evolution(args) as orchestrator:
        base_version = orchestrator.released_version(kind, args.name)
        if base_version is None:
            raise OptimizationError(
                f"{kind.value} {args.name!r} has no released revision to improve"
            )
        proposal = OptimizationProposal(
            asset_kind=kind,
            asset_name=args.name,
            base_version=base_version,
            proposed_version=args.proposed_version
            or _next_patch_version(base_version),
            files=files,
            rationale=args.rationale,
            optimizer_id=args.optimizer_id,
            metadata=_pairs(args.metadata, "--metadata"),
        )
        experiment = orchestrator.stage_proposal(
            proposal,
            component=AgentOptComponent(args.component),
        )
    _write_experiment_output(args.output, experiment)
    _print_experiment(experiment, as_json=args.json)
    return _experiment_exit_code(experiment)


def _evolution_analyze(args: argparse.Namespace) -> int:
    analyzer = SkillLensAnalyzer(
        shlex.split(args.lens_command),
        analyzer_id=args.analyzer_id,
        timeout_seconds=args.timeout,
        working_directory=args.cwd,
    )
    with _open_evolution(args) as orchestrator:
        experiment = orchestrator.analyze_skill(
            args.name,
            analyzer,
            version=args.version,
            task_set=None
            if args.task_set is None
            else _parse_task_set(args.task_set),
            metadata=_pairs(args.metadata, "--metadata"),
        )
    _write_experiment_output(args.output, experiment)
    _print_experiment(experiment, as_json=args.json)
    return _experiment_exit_code(experiment)


def _read_resources(paths: Sequence[Path]) -> dict[str, str]:
    resources: dict[str, str] = {}
    for path in paths:
        key = path.name
        if key in resources:
            raise AgentOptError(f"duplicate resource name {key!r}")
        try:
            resources[key] = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise AgentOptError(
                f"resource {path} is not UTF-8 text"
            ) from exc
    return resources


def _evolution_generate(args: argparse.Namespace) -> int:
    generator = Resource2SkillGenerator(
        shlex.split(args.generator_command),
        generator_id=args.generator_id,
        timeout_seconds=args.timeout,
        working_directory=args.cwd,
    )
    resources = _read_resources(args.resource)
    with _open_evolution(args) as orchestrator:
        experiment = orchestrator.generate_skill(
            args.name,
            generator,
            resources=resources,
            version=args.version,
            instructions=args.instructions,
            target_model=None
            if args.target_model is None
            else _parse_model(args.target_model),
            metadata=_pairs(args.metadata, "--metadata"),
        )
    _write_experiment_output(args.output, experiment)
    _print_experiment(experiment, as_json=args.json)
    return _experiment_exit_code(experiment)


def _evolution_optimize_evaluator(args: argparse.Namespace) -> int:
    optimizer = EvalOptOptimizer(
        shlex.split(args.evalopt_command),
        optimizer_id=args.optimizer_id,
        timeout_seconds=args.timeout,
        working_directory=args.cwd,
    )
    task_set = _parse_task_set(args.task_set)
    evaluator_spec = _load_json_object(args.evaluator_spec, "evaluator spec")
    feedback = (
        None
        if args.feedback is None
        else _load_json_object(args.feedback, "feedback")
    )
    with _open_evolution(args) as orchestrator:
        experiment = orchestrator.optimize_evaluator(
            optimizer,
            task_set,
            evaluator_spec,
            feedback=feedback,
            metadata=_pairs(args.metadata, "--metadata"),
        )
    _write_experiment_output(args.output, experiment)
    _print_experiment(experiment, as_json=args.json)
    return _experiment_exit_code(experiment)


def _evolution_list(args: argparse.Namespace) -> int:
    with _open_evolution(args) as orchestrator:
        experiments = orchestrator.list_experiments()
    if args.json:
        print(
            json.dumps(
                [
                    experiment.model_dump(mode="json")
                    for experiment in experiments
                ],
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    if not experiments:
        print("no evolution experiments")
        return 0
    for experiment in experiments:
        _print_experiment(experiment, as_json=False)
    return 0


def _evolution_show(args: argparse.Namespace) -> int:
    with _open_evolution(args) as orchestrator:
        experiment = orchestrator.get_experiment(args.experiment_id)
    _print_experiment(experiment, as_json=args.json)
    return 0


def _evolution_decide(args: argparse.Namespace) -> int:
    approval = (
        ValidationOutcome.FAILED if args.reject else ValidationOutcome.PASSED
    )
    with _open_evolution(args) as orchestrator:
        experiment = orchestrator.decide_experiment(
            args.experiment_id,
            reviewer=args.reviewer,
            approval=approval,
            rationale=args.reason,
        )
    _print_experiment(experiment, as_json=args.json)
    return 0


def _automation_policy(args: argparse.Namespace) -> AutomationPolicy:
    evaluator = (
        None
        if args.candidate_evaluator_command is None
        else tuple(shlex.split(args.candidate_evaluator_command))
    )
    return AutomationPolicy(
        reviewer=args.reviewer,
        auto_approve=not args.no_auto_approve,
        auto_retire=not args.no_auto_retire,
        materialize=not args.no_materialize,
        sync_agents=not args.no_sync_agents,
        evaluator_command=evaluator,
        evaluator_timeout_seconds=args.evaluator_timeout,
    )


def _automation_engine(args: argparse.Namespace) -> AutomationEngine:
    skills_root = (
        default_skills_root()
        if args.skills_root is None
        else args.skills_root.expanduser()
    )
    return AutomationEngine(
        skills_root,
        args.repo,
        args.database,
        _automation_policy(args),
    )


def _print_automation_report(
    report: AutomationReport, *, as_json: bool, stream: Any | None = None
) -> None:
    if as_json:
        print(
            json.dumps(asdict(report), sort_keys=True),
            file=stream,
            flush=True,
        )
        return
    agents = report.agents
    linked = 0 if agents is None else sum(len(root.linked) for root in agents.roots)
    print(
        f"scanned={report.scanned} valid={report.valid} invalid={report.invalid} "
        f"staged={len(report.staged)} approved={len(report.approved)} "
        f"retired={len(report.retired)} materialized={len(report.materialized)} "
        f"linked={linked} errors={len(report.errors)} dry_run={report.dry_run}",
        file=stream,
        flush=True,
    )
    for error in report.errors:
        print(f"automation error: {error}", file=sys.stderr)


def _automation_run(args: argparse.Namespace) -> int:
    report = _automation_engine(args).run_cycle(dry_run=args.dry_run)
    _print_automation_report(report, as_json=args.json)
    return 1 if report.errors else 0


def _automation_watch(args: argparse.Namespace) -> int:
    engine = _automation_engine(args)

    def emit(report: AutomationReport) -> None:
        _print_automation_report(report, as_json=args.json)

    run_watch_loop(
        engine,
        debounce_seconds=args.debounce,
        max_cycles=args.max_cycles,
        on_report=emit,
    )
    return 0


def _automation_install_service(args: argparse.Namespace) -> int:
    cwd = Path.cwd().resolve()
    skills_root = (
        default_skills_root()
        if args.skills_root is None
        else args.skills_root.expanduser()
    )
    repo = (
        args.repo
        if args.repo.is_absolute()
        else (cwd / args.repo).resolve()
    )
    database = (
        args.database
        if args.database.is_absolute()
        else (cwd / args.database).resolve()
    )
    report = install_automation_service(
        skills_root=skills_root,
        repo=repo,
        database=database,
        reviewer=args.reviewer,
        evaluator_command=args.candidate_evaluator_command,
        evaluator_timeout=args.evaluator_timeout,
        executable=args.executable,
        unit_dir=args.unit_dir,
        enable=not args.no_enable,
    )
    if args.json:
        print(json.dumps(asdict(report), indent=2, sort_keys=True))
    else:
        print(f"service={report.service} enabled={report.enabled}")
    for note in report.notes:
        print(f"note: {note}", file=sys.stderr)
    return 0


def _agentopt_list(args: argparse.Namespace) -> int:
    specs = component_specs()
    if args.json:
        print(
            json.dumps(
                [spec.model_dump(mode="json") for spec in specs],
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    for spec in specs:
        print(
            f"{spec.component.value}\t{spec.status.value}\t"
            f"{spec.display_name}\t{spec.role}"
        )
    return 0


def _runtimes_list(args: argparse.Namespace) -> int:
    profiles = builtin_runtimes()
    if args.json:
        print(
            json.dumps(
                [profile.model_dump(mode="json") for profile in profiles],
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    for profile in profiles:
        print(
            f"{profile.runtime_id}\t{profile.display_name}\t"
            f"{profile.skills_root}"
        )
    return 0


def _runtimes_show(args: argparse.Namespace) -> int:
    try:
        profile = runtime_by_id(args.runtime_id)
    except ValueError as exc:
        raise EvolutionError(str(exc)) from exc
    if args.json:
        print(
            json.dumps(
                profile.model_dump(mode="json"),
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    print(
        f"{profile.runtime_id}\t{profile.display_name}\t"
        f"{profile.skills_root}\t{profile.execution}"
    )
    return 0


def add_agentopt_commands(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        "agentopt", help="inspect Microsoft AgentOpt family components"
    )
    sub = parser.add_subparsers(dest="agentopt_command", required=True)
    list_parser = sub.add_parser(
        "list", aliases=["components"], help="list AgentOpt components"
    )
    list_parser.add_argument("--json", action="store_true")
    list_parser.set_defaults(handler=_agentopt_list)


def add_runtime_commands(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        "runtimes", help="inspect Layer 3 execution runtime profiles"
    )
    sub = parser.add_subparsers(dest="runtimes_command", required=True)
    list_parser = sub.add_parser("list", help="list runtime profiles")
    list_parser.add_argument("--json", action="store_true")
    list_parser.set_defaults(handler=_runtimes_list)
    show_parser = sub.add_parser("show", help="show one runtime profile")
    show_parser.add_argument("runtime_id")
    show_parser.add_argument("--json", action="store_true")
    show_parser.set_defaults(handler=_runtimes_show)


def add_evolution_commands(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        "evolution",
        help="run and track AgentOpt evolution experiments",
    )
    sub = parser.add_subparsers(dest="evolution_command", required=True)

    optimize = sub.add_parser(
        "optimize",
        help="run a SkillOpt or SkillOpt-Sleep optimization experiment",
    )
    optimize.add_argument("name")
    optimize.add_argument(
        "--kind", choices=["skill", "workflow", "prompt"], default="skill"
    )
    optimize.add_argument(
        "--component",
        choices=["skill-opt", "skillopt-sleep"],
        default="skill-opt",
    )
    optimize.add_argument("--version")
    optimize.add_argument("--optimizer-command", required=True)
    optimize.add_argument("--optimizer-id")
    optimize.add_argument("--optimizer-cwd", type=Path)
    optimize.add_argument("--timeout", type=float, default=600)
    optimize.add_argument("--target-model", type=Path)
    optimize.add_argument("--task-set", type=Path)
    optimize.add_argument("--feedback", type=Path)
    optimize.add_argument("--metadata", action="append", metavar="NAME=VALUE")
    optimize.add_argument("--output", type=Path)
    optimize.add_argument("--json", action="store_true")
    optimize.add_argument(
        "--no-usage",
        action="store_true",
        help="do not attach calls/search-bias signals to skill optimizer requests",
    )
    _add_execution_ledger_arguments(optimize)
    _add_storage_arguments(optimize)
    optimize.set_defaults(handler=_evolution_optimize)

    stage = sub.add_parser(
        "stage", help="stage an externally produced proposal as a pending experiment"
    )
    stage.add_argument("name")
    stage.add_argument(
        "--kind", choices=["skill", "workflow", "prompt"], default="skill"
    )
    stage.add_argument("--files-dir", type=Path, required=True)
    stage.add_argument("--rationale", required=True)
    stage.add_argument("--optimizer-id", default="external-optimizer")
    stage.add_argument("--proposed-version")
    stage.add_argument(
        "--component",
        choices=["skill-opt", "skillopt-sleep"],
        default="skill-opt",
    )
    stage.add_argument("--metadata", action="append", metavar="NAME=VALUE")
    stage.add_argument("--output", type=Path)
    stage.add_argument("--json", action="store_true")
    _add_storage_arguments(stage)
    stage.set_defaults(handler=_evolution_stage)

    analyze = sub.add_parser(
        "analyze", help="run a SkillLens skill analysis experiment"
    )
    analyze.add_argument("name")
    analyze.add_argument("--lens-command", required=True)
    analyze.add_argument("--analyzer-id")
    analyze.add_argument("--version")
    analyze.add_argument("--task-set", type=Path)
    analyze.add_argument("--metadata", action="append", metavar="NAME=VALUE")
    analyze.add_argument("--timeout", type=float, default=600)
    analyze.add_argument("--cwd", type=Path)
    analyze.add_argument("--output", type=Path)
    analyze.add_argument("--json", action="store_true")
    _add_storage_arguments(analyze)
    analyze.set_defaults(handler=_evolution_analyze)

    generate = sub.add_parser(
        "generate", help="run a Resource2Skill generation experiment"
    )
    generate.add_argument("name")
    generate.add_argument("--version")
    generate.add_argument("--generator-command", required=True)
    generate.add_argument("--generator-id")
    generate.add_argument(
        "--resource",
        type=Path,
        action="append",
        required=True,
        metavar="FILE",
        help="UTF-8 resource file fed to Resource2Skill; repeatable",
    )
    generate.add_argument("--instructions")
    generate.add_argument("--target-model", type=Path)
    generate.add_argument("--metadata", action="append", metavar="NAME=VALUE")
    generate.add_argument("--timeout", type=float, default=600)
    generate.add_argument("--cwd", type=Path)
    generate.add_argument("--output", type=Path)
    generate.add_argument("--json", action="store_true")
    _add_storage_arguments(generate)
    generate.set_defaults(handler=_evolution_generate)

    evaluator = sub.add_parser(
        "optimize-evaluator", help="run an EvalOpt evaluator optimization experiment"
    )
    evaluator.add_argument("--task-set", type=Path, required=True)
    evaluator.add_argument("--evaluator-spec", type=Path, required=True)
    evaluator.add_argument("--evalopt-command", required=True)
    evaluator.add_argument("--optimizer-id")
    evaluator.add_argument("--feedback", type=Path)
    evaluator.add_argument("--metadata", action="append", metavar="NAME=VALUE")
    evaluator.add_argument("--timeout", type=float, default=600)
    evaluator.add_argument("--cwd", type=Path)
    evaluator.add_argument("--output", type=Path)
    evaluator.add_argument("--json", action="store_true")
    _add_storage_arguments(evaluator)
    evaluator.set_defaults(handler=_evolution_optimize_evaluator)

    list_parser = sub.add_parser("list", help="list evolution experiments")
    list_parser.add_argument("--json", action="store_true")
    _add_storage_arguments(list_parser)
    list_parser.set_defaults(handler=_evolution_list)

    show_parser = sub.add_parser("show", help="show one evolution experiment")
    show_parser.add_argument("experiment_id")
    show_parser.add_argument("--json", action="store_true")
    _add_storage_arguments(show_parser)
    show_parser.set_defaults(handler=_evolution_show)

    decide_parser = sub.add_parser(
        "decide", help="approve or reject a pending experiment candidate"
    )
    decide_parser.add_argument("experiment_id")
    decide_parser.add_argument("--reviewer", required=True)
    decide_parser.add_argument("--reject", action="store_true")
    decide_parser.add_argument("--reason")
    decide_parser.add_argument("--json", action="store_true")
    _add_storage_arguments(decide_parser)
    decide_parser.set_defaults(handler=_evolution_decide)


def add_automation_commands(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        "automation",
        help="event-driven automatic skill library reconciliation",
    )
    sub = parser.add_subparsers(dest="automation_command", required=True)

    def add_common(command: argparse.ArgumentParser) -> None:
        command.add_argument("--skills-root", type=Path)
        command.add_argument("--repo", type=Path, default=_DEFAULT_REPO)
        command.add_argument("--database", type=Path, default=_DEFAULT_DATABASE)
        command.add_argument(
            "--reviewer", default="skill-registry-automation"
        )
        command.add_argument("--no-auto-approve", action="store_true")
        command.add_argument("--no-auto-retire", action="store_true")
        command.add_argument("--no-materialize", action="store_true")
        command.add_argument("--no-sync-agents", action="store_true")
        command.add_argument("--candidate-evaluator-command")
        command.add_argument("--evaluator-timeout", type=float, default=600.0)
        command.add_argument("--json", action="store_true")

    run_parser = sub.add_parser(
        "run", help="run one event-driven reconciliation cycle"
    )
    add_common(run_parser)
    run_parser.add_argument("--dry-run", action="store_true")
    run_parser.set_defaults(handler=_automation_run)

    watch_parser = sub.add_parser(
        "watch", help="watch for filesystem events and reconcile automatically"
    )
    add_common(watch_parser)
    watch_parser.add_argument("--debounce", type=float, default=0.25)
    watch_parser.add_argument("--max-cycles", type=int)
    watch_parser.set_defaults(handler=_automation_watch)

    service_parser = sub.add_parser(
        "install-service",
        help="install and enable the event-driven systemd user service",
    )
    service_parser.add_argument("--skills-root", type=Path)
    service_parser.add_argument("--repo", type=Path, default=_DEFAULT_REPO)
    service_parser.add_argument("--database", type=Path, default=_DEFAULT_DATABASE)
    service_parser.add_argument(
        "--reviewer", default="skill-registry-automation"
    )
    service_parser.add_argument("--candidate-evaluator-command")
    service_parser.add_argument("--evaluator-timeout", type=float, default=600.0)
    service_parser.add_argument("--executable")
    service_parser.add_argument("--unit-dir", type=Path)
    service_parser.add_argument("--no-enable", action="store_true")
    service_parser.add_argument("--json", action="store_true")
    service_parser.set_defaults(handler=_automation_install_service)
