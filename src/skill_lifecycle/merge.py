"""Orchestration for deduplicate, consolidate, compose, and split."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

from skill_lifecycle.domain.errors import LifecycleError
from skill_lifecycle.domain.operation import (
    MergePlan,
    OperationKind,
    Provenance,
    SplitPlan,
)
from skill_lifecycle.domain.revision import (
    ApprovalDecision,
    PromotionStatus,
    RevisionOrigin,
)
from skill_lifecycle.domain.types import SemVer, SkillName
from skill_lifecycle.ports import ContentStore, MetadataRegistry
from skill_lifecycle.service import ImportResult, SkillService
from skill_lifecycle.spec.bundle import parse_skill_bundle
from skill_lifecycle.storage.records import RecordStatus, SkillRecord


class MergeStateError(LifecycleError):
    """The registry or released content does not allow the operation."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class MergeValidation:
    """Sources resolved from the registry, with released content and task sets."""

    plan: MergePlan
    sources: Mapping[SkillName, SkillRecord]
    content: Mapping[SkillName, Mapping[str, bytes]]
    evaluation_task_sets: Mapping[SkillName, frozenset[str]]


@dataclass(frozen=True)
class MergeOutcome:
    """Result of a deduplicate, consolidate, or compose execution."""

    plan: MergePlan
    status: str
    record: SkillRecord | None
    retired: tuple[SkillName, ...] = ()
    import_result: ImportResult | None = None


@dataclass(frozen=True)
class SplitOutcome:
    """One import outcome per split result, in plan order."""

    plan: SplitPlan
    results: Mapping[SkillName, ImportResult]


def _ensure_task_set_coverage(
    required: frozenset[str], declared: tuple[str, ...]
) -> None:
    missing = required - set(declared)
    if missing:
        raise MergeStateError(
            "task_sets must include every source evaluation task set; "
            f"missing: {', '.join(sorted(missing))}"
        )


def _validate_merge_operation(
    plan: MergePlan,
    content: Mapping[SkillName, Mapping[str, bytes]],
    registry: MetadataRegistry,
) -> None:
    if plan.operation is OperationKind.DEDUPLICATE:
        first_name = plan.sources[0]
        first = _normalized(content[first_name])
        for name in plan.sources[1:]:
            if _normalized(content[name]) != first:
                raise MergeStateError(
                    "deduplicate requires identical released content; "
                    f"{name} differs from {first_name}"
                )
        return
    if registry.get_skill(plan.result_name) is not None:
        raise MergeStateError(
            f"{plan.operation.value} creates a new skill, but "
            f"{plan.result_name!r} is already registered"
        )


def _validate_merge_dependencies(
    plan: MergePlan, registry: MetadataRegistry
) -> None:
    for dependency in plan.dependencies:
        dependency_record = registry.get_skill(dependency)
        if dependency_record is None:
            raise MergeStateError(f"unknown dependency {dependency!r}")
        if dependency_record.status is not RecordStatus.ACTIVE:
            raise MergeStateError(f"dependency {dependency!r} is retired")


class MergeService:
    """Validates merge/split plans against releases and executes them.

    Content is never generated here: consolidate and compose require an
    authored, validated bundle, so a merge can never concatenate Markdown.
    """

    def __init__(
        self,
        content_store: ContentStore,
        registry: MetadataRegistry,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._content = content_store
        self._registry = registry
        self._clock = clock or _utc_now
        self._skills = SkillService(content_store, registry, clock=self._clock)

    def _resolve_sources(
        self, names: tuple[SkillName, ...]
    ) -> tuple[
        dict[SkillName, SkillRecord],
        dict[SkillName, Mapping[str, bytes]],
        dict[SkillName, frozenset[str]],
    ]:
        sources: dict[SkillName, SkillRecord] = {}
        content: dict[SkillName, Mapping[str, bytes]] = {}
        task_sets: dict[SkillName, frozenset[str]] = {}
        for name in names:
            record = self._released(name)
            sources[name] = record
            relative = _released_content(self._content, record, name)
            content[name] = relative
            task_sets[name] = _evaluation_task_sets(relative)
        return sources, content, task_sets

    def validate(self, plan: MergePlan) -> MergeValidation:
        """Resolve sources and enforce that original task sets survive."""
        sources, content, task_sets = self._resolve_sources(plan.sources)
        required = frozenset[str]().union(*task_sets.values())
        if not required:
            raise MergeStateError(
                "sources have no evaluations/ task sets, so replayed behaviour "
                "cannot be preserved"
            )
        _ensure_task_set_coverage(required, plan.task_sets)
        _validate_merge_operation(plan, content, self._registry)
        _validate_merge_dependencies(plan, self._registry)
        return MergeValidation(
            plan=plan,
            sources=sources,
            content=content,
            evaluation_task_sets=task_sets,
        )

    @staticmethod
    def _deduplicate_reviewer(reviewer: str | None) -> str:
        if reviewer is None or not reviewer.strip():
            raise MergeStateError(
                "deduplicate retires skills and requires a reviewer"
            )
        return reviewer

    @staticmethod
    def _publish_inputs(
        *,
        operation: OperationKind,
        version: SemVer | None,
        files: Mapping[str, str | bytes] | None,
        decision: ApprovalDecision | None,
    ) -> tuple[SemVer, Mapping[str, str | bytes], ApprovalDecision]:
        if version is None or files is None or decision is None:
            raise MergeStateError(
                f"{operation.value} requires a version, an authored bundle, "
                "and an approval decision"
            )
        return version, files, decision

    def merge(
        self,
        plan: MergePlan,
        *,
        version: SemVer | None = None,
        files: Mapping[str, str | bytes] | None = None,
        decision: ApprovalDecision | None = None,
        reviewer: str | None = None,
    ) -> MergeOutcome:
        """Execute a deduplicate, consolidate, or compose plan.

        Deduplicate retires the redundant sources and keeps the canonical one.
        Consolidate/compose publish an authored bundle and require a decision;
        consolidation then retires the sources while composition keeps them.
        """
        validation = self.validate(plan)
        if plan.operation is OperationKind.DEDUPLICATE:
            return self._deduplicate(
                validation, self._deduplicate_reviewer(reviewer)
            )
        checked_version, checked_files, checked_decision = self._publish_inputs(
            operation=plan.operation,
            version=version,
            files=files,
            decision=decision,
        )
        return self._publish(
            validation,
            checked_version,
            checked_files,
            checked_decision,
        )

    def _validate_split_source(self, plan: SplitPlan) -> None:
        source = self._released(plan.source)
        relative = _released_content(self._content, source, plan.source)
        task_sets = _evaluation_task_sets(relative)
        if not task_sets:
            raise MergeStateError(
                f"{plan.source!r} has no evaluations/ task sets to replay"
            )
        _ensure_task_set_coverage(task_sets, plan.task_sets)

    @staticmethod
    def _require_split_result_maps(
        plan: SplitPlan,
        bundles: Mapping[SkillName, Mapping[str, str | bytes]],
        versions: Mapping[SkillName, SemVer],
    ) -> None:
        if set(bundles) != set(plan.results):
            raise MergeStateError("bundles must provide exactly the split results")
        if set(versions) != set(plan.results):
            raise MergeStateError("versions must cover exactly the split results")

    def _validate_split_bundle(
        self,
        name: SkillName,
        bundles: Mapping[SkillName, Mapping[str, str | bytes]],
    ) -> None:
        if self._registry.get_skill(name) is not None:
            raise MergeStateError(
                f"split creates new skills, but {name!r} is already registered"
            )
        parsed = parse_skill_bundle(bundles[name]).require_skill()
        if parsed.name != name:
            raise MergeStateError(
                f"bundle for {name!r} declares skill {parsed.name!r}"
            )

    def _validate_split_inputs(
        self,
        plan: SplitPlan,
        bundles: Mapping[SkillName, Mapping[str, str | bytes]],
        versions: Mapping[SkillName, SemVer],
        decisions: Mapping[SkillName, ApprovalDecision] | None,
    ) -> None:
        self._require_split_result_maps(plan, bundles, versions)
        for name in plan.results:
            self._validate_split_bundle(name, bundles)
            self._check_decision(decisions, name, versions[name])

    def _import_split_results(
        self,
        plan: SplitPlan,
        bundles: Mapping[SkillName, Mapping[str, str | bytes]],
        versions: Mapping[SkillName, SemVer],
        decisions: Mapping[SkillName, ApprovalDecision] | None,
    ) -> dict[SkillName, ImportResult]:
        results: dict[SkillName, ImportResult] = {}
        for name in plan.results:
            decision = None if decisions is None else decisions.get(name)
            results[name] = self._skills.import_skill(
                bundles[name],
                version=versions[name],
                approval=decision,
                provenance=plan.provenance_for(
                    name, reviewer=None if decision is None else decision.reviewer
                ),
                origin=RevisionOrigin.HUMAN,
                message=f"split {plan.source} -> {name} {versions[name]}",
            )
        return results

    def split(
        self,
        plan: SplitPlan,
        *,
        bundles: Mapping[SkillName, Mapping[str, str | bytes]],
        versions: Mapping[SkillName, SemVer],
        decisions: Mapping[SkillName, ApprovalDecision] | None = None,
    ) -> SplitOutcome:
        """Publish one new skill per split result, validating all bundles first."""
        self._validate_split_source(plan)
        self._validate_split_inputs(plan, bundles, versions, decisions)
        results = self._import_split_results(
            plan, bundles, versions, decisions
        )
        return SplitOutcome(plan=plan, results=results)

    def _deduplicate(
        self, validation: MergeValidation, reviewer: str
    ) -> MergeOutcome:
        plan = validation.plan
        now = self._clock()
        provenance = plan.provenance(reviewer=reviewer)
        canonical = _with_provenance(
            validation.sources[plan.result_name], provenance, now
        )
        self._registry.save_skill(canonical)

        retired: list[SkillName] = []
        for name in plan.sources:
            if name == plan.result_name:
                continue
            record = _with_provenance(validation.sources[name], provenance, now)
            duplicate = record.model_copy(
                update={
                    "status": RecordStatus.RETIRED,
                    "superseded_by": plan.result_name,
                    "retired_at": now,
                }
            )
            self._registry.save_skill(duplicate)
            retired.append(name)
        return MergeOutcome(
            plan=plan,
            status="deduplicated",
            record=canonical,
            retired=tuple(retired),
        )

    def _publish(
        self,
        validation: MergeValidation,
        version: SemVer,
        files: Mapping[str, str | bytes],
        decision: ApprovalDecision,
    ) -> MergeOutcome:
        plan = validation.plan
        parsed = parse_skill_bundle(files).require_skill()
        if parsed.name != plan.result_name:
            raise MergeStateError(
                f"bundle declares skill {parsed.name!r}, not {plan.result_name!r}"
            )
        provenance = plan.provenance(reviewer=decision.reviewer)
        result = self._skills.import_skill(
            files,
            version=version,
            approval=decision,
            dependencies=plan.dependencies,
            provenance=provenance,
            message=f"{plan.operation.value} {plan.result_name} {version}",
        )
        retired: tuple[SkillName, ...] = ()
        promoted = (
            result.promotion is not None
            and result.promotion.status is PromotionStatus.PROMOTED
        )
        if promoted and plan.operation is OperationKind.CONSOLIDATE:
            retired = self._retire_sources(validation, provenance)
        return MergeOutcome(
            plan=plan,
            status=result.status,
            record=result.record,
            retired=retired,
            import_result=result,
        )

    def _retire_sources(
        self, validation: MergeValidation, provenance: Provenance
    ) -> tuple[SkillName, ...]:
        now = self._clock()
        retired: list[SkillName] = []
        for name in validation.plan.sources:
            record = self._registry.get_skill(name)
            if record is None:
                raise MergeStateError(f"source {name!r} disappeared during merge")
            updated = _with_provenance(record, provenance, now).model_copy(
                update={
                    "status": RecordStatus.RETIRED,
                    "superseded_by": provenance.result_name,
                    "retired_at": now,
                }
            )
            self._registry.save_skill(updated)
            retired.append(name)
        return tuple(retired)

    def _released(self, name: SkillName) -> SkillRecord:
        record = self._registry.get_skill(name)
        if record is None:
            raise MergeStateError(f"skill {name!r} is not registered")
        if record.status is not RecordStatus.ACTIVE:
            raise MergeStateError(f"skill {name!r} is retired")
        if record.release.current is None:
            raise MergeStateError(f"skill {name!r} has no released revision")
        return record

    def _check_decision(
        self,
        decisions: Mapping[SkillName, ApprovalDecision] | None,
        name: SkillName,
        version: SemVer,
    ) -> None:
        if decisions is None:
            return
        decision = decisions.get(name)
        if decision is not None and (
            decision.asset_name != name or decision.version != version
        ):
            raise MergeStateError(
                f"decision for {name!r} targets "
                f"{decision.asset_name}@{decision.version}"
            )


def _with_provenance(
    record: SkillRecord, provenance: Provenance, now: datetime
) -> SkillRecord:
    return record.model_copy(
        update={
            "provenance": provenance,
            "provenance_history": (*record.provenance_history, provenance),
            "updated_at": now,
        }
    )


def _released_content(
    content: ContentStore, record: SkillRecord, name: SkillName
) -> Mapping[str, bytes]:
    current = record.release.current
    if current is None:
        raise MergeStateError(f"skill {name!r} has no released revision")
    files = content.read_revision(current.content_ref)
    prefix = f"skills/{name}/"
    return {
        path[len(prefix) :] if path.startswith(prefix) else path: data
        for path, data in files.items()
    }


_NAME_LINE = re.compile(r"(?m)^name:.*$")


def _normalized(content: Mapping[str, bytes]) -> Mapping[str, bytes]:
    """Content used to detect duplicates; the mandatory name field differs."""
    normalized: dict[str, bytes] = {}
    for path, data in content.items():
        if path == "SKILL.md":
            text = data.decode("utf-8")
            normalized[path] = _NAME_LINE.sub(
                "name: <skill>", text, count=1
            ).encode("utf-8")
        else:
            normalized[path] = data
    return normalized


def _evaluation_task_sets(content: Mapping[str, bytes]) -> frozenset[str]:
    prefix = "evaluations/"
    return frozenset(
        path[len(prefix) :].split("/", 1)[0]
        for path in content
        if path.startswith(prefix) and path[len(prefix) :]
    )
