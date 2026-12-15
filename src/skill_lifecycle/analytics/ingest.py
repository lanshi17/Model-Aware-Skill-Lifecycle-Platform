"""Ingest evaluate summaries and JSONL case records into the analytics store."""

from __future__ import annotations

import json
import re
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from skill_lifecycle.analytics.errors import AnalyticsError
from skill_lifecycle.analytics.keys import (
    canonical_json,
    case_natural_key,
    sha256_bytes,
    sha256_text,
    summary_natural_key,
)
from skill_lifecycle.analytics.models import (
    Fact,
    GroupIssue,
    IngestCounts,
    IngestResult,
    SummaryRun,
)
from skill_lifecycle.analytics.store import AnalysisStore
from skill_lifecycle.analytics.validation import (
    ParsedCase,
    ValidationIssue,
    parse_case,
    parse_summary_run,
)
from skill_lifecycle.domain.evaluation import NEW_MODEL_CONFIGS, RunConfig

_CONFIG_AT_PATTERN = re.compile(r'"config"\s*:\s*"([^"]+)"')
_EXPECTED_NEW_CONFIGS = tuple(
    config.value
    for config in RunConfig
    if config in NEW_MODEL_CONFIGS
)


@dataclass
class _Counters:
    total: int = 0
    accepted: int = 0
    quarantined: int = 0
    conflicts: int = 0
    skipped: int = 0

    def snapshot(self) -> IngestCounts:
        return IngestCounts(
            total=self.total,
            accepted=self.accepted,
            quarantined=self.quarantined,
            conflicts=self.conflicts,
            skipped=self.skipped,
        )

    def add(self, other: IngestCounts) -> None:
        self.total += other.total
        self.accepted += other.accepted
        self.quarantined += other.quarantined
        self.conflicts += other.conflicts
        self.skipped += other.skipped


@dataclass(frozen=True)
class _SummaryPayload:
    runs: tuple[Any, ...]
    old_model_id: str | None
    new_model_id: str | None


@dataclass
class _SummaryIndex:
    """O(1) lookup of old/new model context for case records."""

    pairs_by_scope: dict[tuple[str, str], set[tuple[str | None, str | None]]] = (
        field(default_factory=dict)
    )
    pairs_by_config: dict[
        tuple[str, str, str], set[tuple[str | None, str | None]]
    ] = field(default_factory=dict)
    pairs_by_artifact: dict[
        tuple[str, str, str, str], set[tuple[str | None, str | None]]
    ] = field(default_factory=dict)
    old_models: dict[tuple[str, str], set[str]] = field(default_factory=dict)

    @classmethod
    def build(cls, summaries: tuple[SummaryRun, ...]) -> _SummaryIndex:
        index = cls()
        for summary in summaries:
            scope = (summary.task_set_id, summary.evaluator_id)
            pair = (summary.old_model_id, summary.new_model_id)
            if pair[0] is not None or pair[1] is not None:
                index.pairs_by_scope.setdefault(scope, set()).add(pair)
                index.pairs_by_config.setdefault(
                    (scope[0], scope[1], summary.config), set()
                ).add(pair)
                if summary.artifact_ref:
                    index.pairs_by_artifact.setdefault(
                        (
                            scope[0],
                            scope[1],
                            summary.config,
                            summary.artifact_ref,
                        ),
                        set(),
                    ).add(pair)
            if summary.old_model_id is not None:
                index.old_models.setdefault(scope, set()).add(
                    summary.old_model_id
                )
        return index

    def models_for(self, values: dict[str, Any]) -> tuple[str | None, str | None]:
        scope = (values["task_set_id"], values["evaluator_id"])
        config = values["config"]
        artifact = values.get("artifact_ref") or ""
        if artifact:
            pair = _unique_pair(
                self.pairs_by_artifact.get(
                    (scope[0], scope[1], config, artifact), set()
                )
            )
            if pair != (None, None):
                return pair
        pair = _unique_pair(
            self.pairs_by_config.get((scope[0], scope[1], config), set())
        )
        if pair != (None, None):
            return pair
        return _unique_pair(self.pairs_by_scope.get(scope, set()))

    def old_models_for(self, task_set: str, evaluator: str) -> set[str]:
        return self.old_models.get((task_set, evaluator), set())


def _unique_pair(
    pairs: set[tuple[str | None, str | None]],
) -> tuple[str | None, str | None]:
    if len(pairs) == 1:
        return next(iter(pairs))
    return None, None


@dataclass
class _IssueAccumulator:
    missing: dict[tuple[str, str, str, str, str], set[str]] = field(default_factory=dict)
    anchors: dict[tuple[str, str, str, str, str], tuple[str, int]] = field(
        default_factory=dict
    )
    details: dict[tuple[str, str, str, str, str], set[str]] = field(
        default_factory=dict
    )

    def add_missing(
        self,
        *,
        task_set_id: str,
        evaluator_id: str,
        model_id: str,
        missing: set[str],
        anchor: tuple[str, int],
    ) -> None:
        key = ("INCOMPLETE_CONFIG", task_set_id, evaluator_id, model_id, "")
        self.missing.setdefault(key, set()).update(missing)
        self._keep_anchor(key, anchor)

    def anchor(
        self,
        *,
        code: str,
        task_set_id: str,
        evaluator_id: str,
        model_id: str,
        config: str,
        anchor: tuple[str, int],
        detail: str,
    ) -> None:
        key = (code, task_set_id, evaluator_id, model_id, config)
        self._keep_anchor(key, anchor)
        self.details.setdefault(key, set()).add(detail)

    def _keep_anchor(
        self, key: tuple[str, str, str, str, str], anchor: tuple[str, int]
    ) -> None:
        current = self.anchors.get(key)
        if current is None or anchor < current:
            self.anchors[key] = anchor


def ingest_directory(
    directory: Path | str,
    store: AnalysisStore,
    *,
    batch_id: str | None = None,
    now: datetime | None = None,
) -> IngestResult:
    """Scan ``*.jsonl`` and evaluation-summary ``*.json`` below ``directory``.

    JSONL total counts non-empty lines. Summary runs are counted separately.
    Unrelated JSON objects are recorded as ignored input files, not quarantined.
    """
    root = Path(directory)
    if not root.is_dir():
        raise AnalyticsError(f"ingest directory {root} does not exist")
    timestamp = _timestamp(now)
    resolved_batch = batch_id or f"batch-{_compact_timestamp(now)}-{uuid.uuid4().hex[:8]}"
    discovered = sorted(
        (
            path
            for path in root.rglob("*")
            if path.is_file() and path.suffix.lower() in {".json", ".jsonl"}
        ),
        key=lambda path: path.relative_to(root).as_posix(),
    )
    # Summaries are processed first so model/evaluator context is available
    # to every JSONL file, regardless of directory sort order.
    files = [
        path for path in discovered if path.suffix.lower() == ".json"
    ] + [path for path in discovered if path.suffix.lower() == ".jsonl"]
    old_models_by_scope = _scan_old_models(
        [path for path in files if path.suffix.lower() == ".jsonl"]
    )

    case_totals = _Counters()
    summary_totals = _Counters()
    files_skipped = 0
    files_scanned = len(files)
    summary_index: _SummaryIndex | None = None

    with store.transaction():
        store.start_batch(
            batch_id=resolved_batch,
            started_at=timestamp,
            input_root=str(root.resolve()),
        )
        # Load caches only after BEGIN IMMEDIATE acquires the write lock;
        # otherwise a concurrent first ingest could leave them stale.
        existing_facts = {fact.natural_key: fact for fact in store.all_facts()}
        known_case_ids = {
            (
                fact.task_set_id,
                fact.evaluator_id,
                fact.model_id,
                fact.config,
                fact.case_id,
            )
            for fact in existing_facts.values()
        }
        fact_old_models: dict[tuple[str, str], set[str]] = {}
        for fact in existing_facts.values():
            if fact.config == RunConfig.OLD_MODEL_OLD_SKILL.value:
                fact_old_models.setdefault(
                    (fact.task_set_id, fact.evaluator_id), set()
                ).add(fact.model_id)

        for path in files:
            relative = path.relative_to(root).as_posix()
            data = path.read_bytes()
            content_hash = sha256_bytes(data)
            existing_file = store.find_source_file(relative, content_hash)
            if existing_file is not None:
                files_skipped += 1
                if path.suffix.lower() == ".jsonl":
                    counts = IngestCounts(
                        total=existing_file.record_count,
                        skipped=existing_file.record_count,
                    )
                    case_totals.add(counts)
                else:
                    counts = IngestCounts(
                        total=existing_file.summary_run_count,
                        skipped=existing_file.summary_run_count,
                    )
                    summary_totals.add(counts)
                store.record_batch_file(
                    batch_id=resolved_batch,
                    file_id=existing_file.file_id,
                    status="skipped_unchanged",
                    counts=counts,
                )
                continue

            if path.suffix.lower() == ".jsonl":
                if summary_index is None:
                    summary_index = _SummaryIndex.build(store.all_summaries())
                file_counts = _ingest_jsonl(
                    path=path,
                    relative=relative,
                    data=data,
                    content_hash=content_hash,
                    store=store,
                    batch_id=resolved_batch,
                    timestamp=timestamp,
                    directory_old_models=old_models_by_scope,
                    summary_index=summary_index,
                    existing_facts=existing_facts,
                    known_case_ids=known_case_ids,
                    fact_old_models=fact_old_models,
                )
                case_totals.add(file_counts.snapshot())
            else:
                file_counts = _ingest_summary_json(
                    path=path,
                    relative=relative,
                    data=data,
                    content_hash=content_hash,
                    store=store,
                    batch_id=resolved_batch,
                    timestamp=timestamp,
                )
                summary_totals.add(file_counts.snapshot())

        summaries = store.all_summaries()
        facts = store.all_facts()
        group_issues = _detect_group_issues(facts, summaries)
        store.replace_group_issues(
            group_issues, batch_id=resolved_batch, created_at=timestamp
        )
        store.finish_batch(
            resolved_batch,
            cases=case_totals.snapshot(),
            summaries=summary_totals.snapshot(),
        )

    return IngestResult(
        batch_id=resolved_batch,
        case_records=case_totals.snapshot(),
        summary_runs=summary_totals.snapshot(),
        files_scanned=files_scanned,
        files_skipped=files_skipped,
        group_issues=len(group_issues),
    )


def _scan_old_models(paths: list[Path]) -> dict[tuple[str, str], set[str]]:
    """Pre-scan old-config models so file order cannot hide a mismatch."""
    result: dict[tuple[str, str], set[str]] = {}
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                raw: Any = json.loads(line)
            except ValueError:
                continue
            if not isinstance(raw, dict):
                continue
            if raw.get("config") != RunConfig.OLD_MODEL_OLD_SKILL.value:
                continue
            task_set = raw.get("task_set_id")
            evaluator = raw.get("evaluator_id")
            model = raw.get("model_id")
            if (
                isinstance(task_set, str)
                and isinstance(evaluator, str)
                and isinstance(model, str)
                and task_set
                and evaluator
                and model
            ):
                result.setdefault((task_set, evaluator), set()).add(model)
    return result


def _ingest_jsonl(
    *,
    path: Path,
    relative: str,
    data: bytes,
    content_hash: str,
    store: AnalysisStore,
    batch_id: str,
    timestamp: str,
    directory_old_models: dict[tuple[str, str], set[str]],
    summary_index: _SummaryIndex,
    existing_facts: dict[str, Fact],
    known_case_ids: set[tuple[str, str, str, str, str]],
    fact_old_models: dict[tuple[str, str], set[str]],
) -> _Counters:
    counters = _Counters()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        line_count = 1
        record_count = 1
        file_id = store.insert_source_file(
            relative_path=relative,
            content_hash=content_hash,
            kind="cases",
            line_count=line_count,
            record_count=record_count,
            summary_run_count=0,
            batch_id=batch_id,
            seen_at=timestamp,
        )
        counters.total = 1
        counters.quarantined = 1
        store.add_quarantine(
            batch_id=batch_id,
            category="quarantined",
            reason_code="PARSE_ERROR",
            detail=f"file is not valid UTF-8: {exc}",
            source_path=relative,
            line_number=1,
            created_at=timestamp,
        )
        store.record_batch_file(
            batch_id=batch_id,
            file_id=file_id,
            status="processed",
            counts=counters.snapshot(),
        )
        return counters

    lines = text.splitlines()
    non_empty = [(number, line) for number, line in enumerate(lines, start=1) if line.strip()]
    record_count = len(non_empty)
    file_id = store.insert_source_file(
        relative_path=relative,
        content_hash=content_hash,
        kind="cases",
        line_count=len(lines),
        record_count=record_count,
        summary_run_count=0,
        batch_id=batch_id,
        seen_at=timestamp,
    )

    prepared: list[ParsedCase] = []
    for number, line in non_empty:
        try:
            raw = json.loads(line)
        except ValueError as exc:
            prepared.append(
                ParsedCase(
                    line_number=number,
                    raw_text=line,
                    raw=None,
                    values=None,
                    issues=(
                        ValidationIssue(
                            "PARSE_ERROR", f"line is not valid JSON: {exc}"
                        ),
                    ),
                    record_hash=sha256_text(line),
                    payload_hash=sha256_text(line),
                )
            )
        else:
            prepared.append(parse_case(raw, line_number=number, raw_text=line))

    expected_task_set = _majority_string(prepared, "task_set_id")
    expected_evaluator = _majority_string(prepared, "evaluator_id")
    local_old_models = {
        record.values["model_id"]
        for record in prepared
        if record.values is not None
        and record.values["config"] == RunConfig.OLD_MODEL_OLD_SKILL.value
    }
    inserted_this_batch: set[str] = set()

    for record in prepared:
        counters.total += 1
        values = record.values
        issues = list(record.issues)
        if values is not None:
            if (
                expected_task_set is not None
                and values["task_set_id"]
                and values["task_set_id"] != expected_task_set
            ):
                issues.append(
                    ValidationIssue(
                        "INCONSISTENT_TASK_SET",
                        f"file uses task_set_id {expected_task_set!r}; "
                        f"this line uses {values['task_set_id']!r}",
                    )
                )
            if (
                expected_evaluator is not None
                and values["evaluator_id"]
                and values["evaluator_id"] != expected_evaluator
            ):
                issues.append(
                    ValidationIssue(
                        "INCONSISTENT_EVALUATOR",
                        f"file uses evaluator_id {expected_evaluator!r}; "
                        f"this line uses {values['evaluator_id']!r}",
                    )
                )
            scope = (values["task_set_id"], values["evaluator_id"])
            known_old_models = (
                local_old_models
                | directory_old_models.get(scope, set())
                | fact_old_models.get(scope, set())
                | summary_index.old_models_for(*scope)
            )
            issues.extend(
                _model_config_issues(
                    values,
                    summary_index,
                    known_old_models,
                )
            )

        if issues:
            counters.quarantined += 1
            _add_case_issues(
                store=store,
                batch_id=batch_id,
                category="quarantined",
                issues=issues,
                record=record,
                relative=relative,
                timestamp=timestamp,
            )
            continue

        assert values is not None
        natural_key = case_natural_key(
            task_set_id=values["task_set_id"],
            evaluator_id=values["evaluator_id"],
            model_id=values["model_id"],
            config=values["config"],
            asset_version=values["asset_version"],
            workflow_version=values["workflow_version"],
            case_id=values["case_id"],
        )
        existing = existing_facts.get(natural_key)
        case_scope = (
            values["task_set_id"],
            values["evaluator_id"],
            values["model_id"],
            values["config"],
            values["case_id"],
        )

        if natural_key in inserted_this_batch and existing is not None:
            if existing.payload_hash == record.payload_hash:
                reason = "DUPLICATE_NATURAL_KEY"
                detail = "same natural key and identical outcome already seen in this batch"
                category = "quarantined"
                counters.quarantined += 1
            else:
                reason = "NATURAL_KEY_CONFLICT"
                detail = (
                    "same natural key but different outcome; first version retained "
                    f"(fact_id={existing.fact_id}, source={existing.source_path}:"
                    f"{existing.source_line})"
                )
                category = "conflict"
                counters.conflicts += 1
            issues_for_duplicate = [
                ValidationIssue(reason, detail),
                ValidationIssue(
                    "DUPLICATE_NATURAL_KEY",
                    "natural key already appeared in this batch",
                ),
                ValidationIssue(
                    "DUPLICATE_CASE_ID",
                    "case_id repeats within the same model/config scope",
                ),
            ]
            _add_case_issues(
                store=store,
                batch_id=batch_id,
                category=category,
                issues=issues_for_duplicate,
                record=record,
                relative=relative,
                timestamp=timestamp,
            )
            continue

        if existing is not None:
            if existing.payload_hash == record.payload_hash:
                counters.skipped += 1
            else:
                counters.conflicts += 1
                _add_case_issues(
                    store=store,
                    batch_id=batch_id,
                    category="conflict",
                    issues=[
                        ValidationIssue(
                            "NATURAL_KEY_CONFLICT",
                            "same natural key but different outcome; first version "
                            f"retained (fact_id={existing.fact_id}, "
                            f"source={existing.source_path}:{existing.source_line})",
                        ),
                        ValidationIssue(
                            "DUPLICATE_NATURAL_KEY",
                            "natural key already exists in the fact table",
                        ),
                    ],
                    record=record,
                    relative=relative,
                    timestamp=timestamp,
                )
            continue

        if case_scope in known_case_ids:
            counters.quarantined += 1
            _add_case_issues(
                store=store,
                batch_id=batch_id,
                category="quarantined",
                issues=[
                    ValidationIssue(
                        "DUPLICATE_CASE_ID",
                        "case_id already exists for this task set, evaluator, model, "
                        "and config with different version dimensions",
                    )
                ],
                record=record,
                relative=relative,
                timestamp=timestamp,
            )
            continue

        fact_id = store.insert_fact(
            natural_key=natural_key,
            values=values,
            payload_hash=record.payload_hash,
            payload_json=canonical_json(record.raw),
            source_file_id=file_id,
            source_line=record.line_number,
            batch_id=batch_id,
            ingested_at=timestamp,
        )
        inserted = store.fact_by_key(natural_key)
        if inserted is None:  # pragma: no cover - defensive consistency check
            raise AnalyticsError(f"failed to read inserted fact {fact_id}")
        existing_facts[natural_key] = inserted
        inserted_this_batch.add(natural_key)
        known_case_ids.add(case_scope)
        if values["config"] == RunConfig.OLD_MODEL_OLD_SKILL.value:
            fact_old_models.setdefault(
                (values["task_set_id"], values["evaluator_id"]), set()
            ).add(values["model_id"])
        counters.accepted += 1

    store.record_batch_file(
        batch_id=batch_id,
        file_id=file_id,
        status="processed",
        counts=counters.snapshot(),
    )
    return counters


def _ingest_summary_json(
    *,
    path: Path,
    relative: str,
    data: bytes,
    content_hash: str,
    store: AnalysisStore,
    batch_id: str,
    timestamp: str,
) -> _Counters:
    counters = _Counters()
    try:
        text = data.decode("utf-8")
        payload: Any = json.loads(text)
    except (UnicodeDecodeError, ValueError) as exc:
        line_count = 1
        file_id = store.insert_source_file(
            relative_path=relative,
            content_hash=content_hash,
            kind="summary",
            line_count=line_count,
            record_count=0,
            summary_run_count=1,
            batch_id=batch_id,
            seen_at=timestamp,
        )
        counters.total = 1
        counters.quarantined = 1
        store.add_quarantine(
            batch_id=batch_id,
            category="quarantined",
            reason_code="SUMMARY_PARSE_ERROR",
            detail=f"summary JSON cannot be parsed: {exc}",
            source_path=relative,
            line_number=1,
            created_at=timestamp,
        )
        store.record_batch_file(
            batch_id=batch_id,
            file_id=file_id,
            status="processed",
            counts=counters.snapshot(),
        )
        return counters

    try:
        extracted = _extract_summary(payload)
    except AnalyticsError as exc:
        file_id = store.insert_source_file(
            relative_path=relative,
            content_hash=content_hash,
            kind="summary",
            line_count=len(text.splitlines()),
            record_count=0,
            summary_run_count=1,
            batch_id=batch_id,
            seen_at=timestamp,
        )
        counters.total = 1
        counters.quarantined = 1
        store.add_quarantine(
            batch_id=batch_id,
            category="quarantined",
            reason_code="SUMMARY_INVALID",
            detail=str(exc),
            source_path=relative,
            line_number=1,
            record_json=canonical_json(payload),
            created_at=timestamp,
        )
        store.record_batch_file(
            batch_id=batch_id,
            file_id=file_id,
            status="processed",
            counts=counters.snapshot(),
        )
        return counters

    if extracted is None:
        line_count = len(text.splitlines())
        store.insert_source_file(
            relative_path=relative,
            content_hash=content_hash,
            kind="ignored_json",
            line_count=line_count,
            record_count=0,
            summary_run_count=0,
            batch_id=batch_id,
            seen_at=timestamp,
        )
        return counters

    runs = extracted.runs
    line_numbers = _config_line_numbers(text)
    line_count = len(text.splitlines())
    file_id = store.insert_source_file(
        relative_path=relative,
        content_hash=content_hash,
        kind="summary",
        line_count=line_count,
        record_count=0,
        summary_run_count=len(runs),
        batch_id=batch_id,
        seen_at=timestamp,
    )

    expected_task_set = _majority_raw_string(runs, "task_set_id")
    expected_evaluator = _majority_raw_string(runs, "evaluator_id")
    old_model, new_model = _comparison_models(extracted, runs)

    for index, raw_run in enumerate(runs):
        counters.total += 1
        line_number = line_numbers[index] if index < len(line_numbers) else 1
        if not isinstance(raw_run, dict):
            counters.quarantined += 1
            store.add_quarantine(
                batch_id=batch_id,
                category="quarantined",
                reason_code="RECORD_NOT_OBJECT",
                detail="summary run must be a JSON object",
                source_path=relative,
                line_number=line_number,
                record_json=canonical_json(raw_run),
                created_at=timestamp,
            )
            continue

        parsed = parse_summary_run(
            raw_run,
            old_model_id=old_model,
            new_model_id=new_model,
        )
        identity = _summary_identity(raw_run)
        context_issues = _summary_context_issues(
            raw_run,
            expected_task_set=expected_task_set,
            expected_evaluator=expected_evaluator,
            old_model=old_model,
            new_model=new_model,
        )
        if context_issues:
            counters.quarantined += 1
            _add_summary_issues(
                store=store,
                batch_id=batch_id,
                issues=(*parsed.issues, *context_issues),
                raw_run=raw_run,
                relative=relative,
                line_number=line_number,
                timestamp=timestamp,
            )
            continue
        if not parsed.storable or parsed.values is None:
            counters.quarantined += 1
            _add_summary_issues(
                store=store,
                batch_id=batch_id,
                issues=parsed.issues
                or (ValidationIssue("INVALID_SUMMARY", "summary run cannot be stored"),),
                raw_run=raw_run,
                relative=relative,
                line_number=line_number,
                timestamp=timestamp,
            )
            continue

        values = parsed.values
        natural_key = summary_natural_key(
            task_set_id=values["task_set_id"],
            evaluator_id=values["evaluator_id"],
            model_id=values["model_id"],
            config=values["config"],
            asset_version=values["asset_version"],
            workflow_version=values["workflow_version"],
        )
        existing = store.summary_by_key(natural_key)
        if parsed.issues:
            if existing is None:
                store.insert_summary(
                    natural_key=natural_key,
                    values=values,
                    valid=False,
                    payload_hash=parsed.payload_hash,
                    payload_json=canonical_json(raw_run),
                    source_file_id=file_id,
                    source_line=line_number,
                    batch_id=batch_id,
                    ingested_at=timestamp,
                )
            counters.quarantined += 1
            _add_summary_issues(
                store=store,
                batch_id=batch_id,
                issues=parsed.issues,
                raw_run=raw_run,
                relative=relative,
                line_number=line_number,
                timestamp=timestamp,
            )
            continue

        if existing is not None:
            if existing.payload_hash == parsed.payload_hash:
                counters.skipped += 1
            else:
                counters.conflicts += 1
                store.add_quarantine(
                    batch_id=batch_id,
                    category="conflict",
                    reason_code="SUMMARY_KEY_CONFLICT",
                    detail=(
                        "same summary natural key but different content; first version "
                        f"retained (summary_run_id={existing.summary_run_id}, "
                        f"source={existing.source_path}:{existing.source_line})"
                    ),
                    source_path=relative,
                    line_number=line_number,
                    record_hash=parsed.payload_hash,
                    record_json=canonical_json(raw_run),
                    **identity,
                    created_at=timestamp,
                )
            continue

        store.insert_summary(
            natural_key=natural_key,
            values=values,
            valid=True,
            payload_hash=parsed.payload_hash,
            payload_json=canonical_json(raw_run),
            source_file_id=file_id,
            source_line=line_number,
            batch_id=batch_id,
            ingested_at=timestamp,
        )
        counters.accepted += 1

    store.record_batch_file(
        batch_id=batch_id,
        file_id=file_id,
        status="processed",
        counts=counters.snapshot(),
    )
    return counters


def _extract_summary(payload: Any) -> _SummaryPayload | None:
    comparison: Any
    if isinstance(payload, dict) and "comparison" in payload:
        comparison = payload["comparison"]
    elif isinstance(payload, dict) and "runs" in payload:
        comparison = payload
    elif isinstance(payload, list):
        comparison = {"runs": payload}
    else:
        return None

    if not isinstance(comparison, dict):
        raise AnalyticsError("evaluate summary 'comparison' must be an object")
    runs = comparison.get("runs")
    if not isinstance(runs, list):
        raise AnalyticsError("evaluate summary must contain a 'runs' list")
    old_model = comparison.get("old_model_id")
    new_model = comparison.get("new_model_id")
    return _SummaryPayload(
        runs=tuple(runs),
        old_model_id=old_model if isinstance(old_model, str) else None,
        new_model_id=new_model if isinstance(new_model, str) else None,
    )


def _comparison_models(
    payload: _SummaryPayload, runs: tuple[Any, ...]
) -> tuple[str | None, str | None]:
    old_model = payload.old_model_id
    new_model = payload.new_model_id
    if old_model is None:
        old_models = {
            raw["model_id"]
            for raw in runs
            if isinstance(raw, dict)
            and raw.get("config") == RunConfig.OLD_MODEL_OLD_SKILL.value
            and isinstance(raw.get("model_id"), str)
            and raw["model_id"].strip()
        }
        if len(old_models) == 1:
            old_model = next(iter(old_models))
    if new_model is None:
        new_models = {
            raw["model_id"]
            for raw in runs
            if isinstance(raw, dict)
            and raw.get("config") in {config.value for config in NEW_MODEL_CONFIGS}
            and isinstance(raw.get("model_id"), str)
            and raw["model_id"].strip()
        }
        if len(new_models) == 1:
            new_model = next(iter(new_models))
    return old_model, new_model


def _summary_context_issues(
    raw_run: dict[str, Any],
    *,
    expected_task_set: str | None,
    expected_evaluator: str | None,
    old_model: str | None,
    new_model: str | None,
) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    task_set = raw_run.get("task_set_id")
    evaluator = raw_run.get("evaluator_id")
    if (
        expected_task_set is not None
        and isinstance(task_set, str)
        and task_set
        and task_set != expected_task_set
    ):
        issues.append(
            ValidationIssue(
                "INCONSISTENT_TASK_SET",
                f"summary uses task_set_id {expected_task_set!r}; "
                f"this run uses {task_set!r}",
            )
        )
    if (
        expected_evaluator is not None
        and isinstance(evaluator, str)
        and evaluator
        and evaluator != expected_evaluator
    ):
        issues.append(
            ValidationIssue(
                "INCONSISTENT_EVALUATOR",
                f"summary uses evaluator_id {expected_evaluator!r}; "
                f"this run uses {evaluator!r}",
            )
        )

    config = raw_run.get("config")
    model = raw_run.get("model_id")
    if not isinstance(config, str) or not isinstance(model, str) or not model:
        return issues
    if config == RunConfig.OLD_MODEL_OLD_SKILL.value:
        if old_model is not None and model != old_model:
            issues.append(
                ValidationIssue(
                    "MODEL_CONFIG_MISMATCH",
                    f"{config} requires old model {old_model!r}, got {model!r}",
                )
            )
    elif config in {item.value for item in NEW_MODEL_CONFIGS}:
        if old_model is not None and model == old_model and old_model != new_model:
            issues.append(
                ValidationIssue(
                    "MODEL_CONFIG_MISMATCH",
                    f"old model {model!r} is only allowed in old-model+old-skill",
                )
            )
        elif new_model is not None and model != new_model:
            issues.append(
                ValidationIssue(
                    "MODEL_CONFIG_MISMATCH",
                    f"{config} requires new model {new_model!r}, got {model!r}",
                )
            )
    return issues


def _majority_string(prepared: list[ParsedCase], field: str) -> str | None:
    return _majority_raw_string(
        tuple(record.raw for record in prepared if record.raw is not None), field
    )


def _majority_raw_string(runs: tuple[Any, ...], field: str) -> str | None:
    values: list[str] = []
    for raw in runs:
        if not isinstance(raw, dict):
            continue
        value = raw.get(field)
        if isinstance(value, str) and value.strip():
            values.append(value)
    if not values:
        return None
    counts = Counter(values)
    best_value: str | None = None
    best_count = -1
    for value in values:
        count = counts[value]
        if count > best_count:
            best_value = value
            best_count = count
    return best_value


def _model_config_issues(
    values: dict[str, Any],
    summary_index: _SummaryIndex,
    known_old_models: set[str],
) -> list[ValidationIssue]:
    config = values["config"]
    model = values["model_id"]
    task_set = values["task_set_id"]
    evaluator = values["evaluator_id"]
    if not config or not model or not task_set or not evaluator:
        return []

    old_model = values.get("old_model_id")
    new_model = values.get("new_model_id")
    if old_model is None or new_model is None:
        summary_old, summary_new = summary_index.models_for(values)
        if old_model is None:
            old_model = summary_old
        if new_model is None:
            new_model = summary_new

    issues: list[ValidationIssue] = []
    if config == RunConfig.OLD_MODEL_OLD_SKILL.value:
        if old_model is not None and model != old_model:
            issues.append(
                ValidationIssue(
                    "MODEL_CONFIG_MISMATCH",
                    f"{config} requires old model {old_model!r}, got {model!r}",
                )
            )
    else:
        if new_model is not None and model != new_model:
            issues.append(
                ValidationIssue(
                    "MODEL_CONFIG_MISMATCH",
                    f"{config} requires new model {new_model!r}, got {model!r}",
                )
            )
        if new_model is None:
            old_models = set(known_old_models)
            if old_model is not None:
                old_models.add(old_model)
            if len(old_models) == 1 and model == next(iter(old_models)):
                issues.append(
                    ValidationIssue(
                        "MODEL_CONFIG_MISMATCH",
                        f"old model {model!r} is only allowed in "
                        "old-model+old-skill",
                    )
                )
    return issues


def _add_case_issues(
    *,
    store: AnalysisStore,
    batch_id: str,
    category: str,
    issues: list[ValidationIssue],
    record: ParsedCase,
    relative: str,
    timestamp: str,
) -> None:
    values = record.values or {}
    for issue in issues:
        store.add_quarantine(
            batch_id=batch_id,
            category=category,
            reason_code=issue.reason_code,
            detail=issue.detail,
            source_path=relative,
            line_number=record.line_number,
            record_hash=record.record_hash,
            record_json=record.raw_text,
            task_set_id=values.get("task_set_id") or _raw_string(record.raw, "task_set_id"),
            evaluator_id=values.get("evaluator_id")
            or _raw_string(record.raw, "evaluator_id"),
            model_id=values.get("model_id") or _raw_string(record.raw, "model_id"),
            config=values.get("config") or _raw_string(record.raw, "config"),
            case_id=values.get("case_id") or _raw_string(record.raw, "case_id"),
            created_at=timestamp,
        )


def _add_summary_issues(
    *,
    store: AnalysisStore,
    batch_id: str,
    issues: tuple[ValidationIssue, ...] | list[ValidationIssue],
    raw_run: dict[str, Any],
    relative: str,
    line_number: int,
    timestamp: str,
) -> None:
    identity = _summary_identity(raw_run)
    for issue in issues:
        store.add_quarantine(
            batch_id=batch_id,
            category="quarantined",
            reason_code=issue.reason_code,
            detail=issue.detail,
            source_path=relative,
            line_number=line_number,
            record_hash=sha256_text(canonical_json(raw_run)),
            record_json=canonical_json(raw_run),
            **identity,
            created_at=timestamp,
        )


def _summary_identity(raw_run: dict[str, Any]) -> dict[str, str | None]:
    return {
        "task_set_id": _raw_string(raw_run, "task_set_id"),
        "evaluator_id": _raw_string(raw_run, "evaluator_id"),
        "model_id": _raw_string(raw_run, "model_id"),
        "config": _raw_string(raw_run, "config"),
    }


def _raw_string(raw: dict[str, Any] | None, field: str) -> str | None:
    if raw is None:
        return None
    value = raw.get(field)
    return value if isinstance(value, str) else None


def _config_line_numbers(text: str) -> list[int]:
    return [
        text.count("\n", 0, match.start()) + 1
        for match in _CONFIG_AT_PATTERN.finditer(text)
    ]


def _detect_group_issues(
    facts: tuple[Fact, ...], summaries: tuple[SummaryRun, ...]
) -> list[GroupIssue]:
    accumulator = _IssueAccumulator()

    summary_scopes: dict[tuple[str, str, str], list[SummaryRun]] = {}
    for summary in summaries:
        model = summary.new_model_id or summary.model_id
        scope_key = (summary.task_set_id, summary.evaluator_id, model)
        summary_scopes.setdefault(scope_key, []).append(summary)

    for (task_set, evaluator, model), runs in summary_scopes.items():
        present = {run.config for run in runs}
        missing = {config.value for config in RunConfig if config.value not in present}
        anchor = _summary_anchor(runs)
        if missing:
            accumulator.add_missing(
                task_set_id=task_set,
                evaluator_id=evaluator,
                model_id=model,
                missing=missing,
                anchor=anchor,
            )
        if RunConfig.NEW_NO_SKILL.value not in present:
            accumulator.anchor(
                code="MISSING_BASELINE",
                task_set_id=task_set,
                evaluator_id=evaluator,
                model_id=model,
                config=RunConfig.NEW_NO_SKILL.value,
                anchor=anchor,
                detail="summary comparison has no new-model+no-skill run",
            )

    fact_scopes: dict[tuple[str, str, str], list[Fact]] = {}
    for fact in facts:
        if fact.config in NEW_MODEL_CONFIGS:
            scope_key = (fact.task_set_id, fact.evaluator_id, fact.model_id)
            fact_scopes.setdefault(scope_key, []).append(fact)

    for (task_set, evaluator, model), scope_facts in fact_scopes.items():
        present = {fact.config for fact in scope_facts}
        missing = set(_EXPECTED_NEW_CONFIGS) - present
        anchor = _fact_anchor(scope_facts)
        if missing:
            accumulator.add_missing(
                task_set_id=task_set,
                evaluator_id=evaluator,
                model_id=model,
                missing=missing,
                anchor=anchor,
            )
        if (
            RunConfig.NEW_NO_SKILL.value not in present
            and any(fact.config != RunConfig.NEW_NO_SKILL.value for fact in scope_facts)
        ):
            accumulator.anchor(
                code="MISSING_BASELINE",
                task_set_id=task_set,
                evaluator_id=evaluator,
                model_id=model,
                config=RunConfig.NEW_NO_SKILL.value,
                anchor=anchor,
                detail="no accepted new-model+no-skill cases for this model/task set",
            )

    issues: list[GroupIssue] = []
    for (code, task_set, evaluator, model, config), missing in accumulator.missing.items():
        anchor = accumulator.anchors[(code, task_set, evaluator, model, config)]
        issues.append(
            GroupIssue(
                reason_code=code,
                detail="missing configurations: " + ", ".join(sorted(missing)),
                task_set_id=task_set,
                evaluator_id=evaluator,
                model_id=model,
                config=config or None,
                source_path=anchor[0],
                line_number=anchor[1],
            )
        )
    for issue_key, anchor in accumulator.anchors.items():
        code, task_set, evaluator, model, config = issue_key
        if code == "INCOMPLETE_CONFIG":
            continue
        details = accumulator.details.get(issue_key, set())
        issues.append(
            GroupIssue(
                reason_code=code,
                detail="; ".join(sorted(details))
                or f"no accepted {config} cases for this model/task set",
                task_set_id=task_set,
                evaluator_id=evaluator,
                model_id=model,
                config=config,
                source_path=anchor[0],
                line_number=anchor[1],
            )
        )

    fact_run_keys = {
        (
            fact.task_set_id,
            fact.evaluator_id,
            fact.model_id,
            fact.config,
            fact.asset_version,
            fact.workflow_version,
        )
        for fact in facts
    }
    for summary in summaries:
        summary_key = (
            summary.task_set_id,
            summary.evaluator_id,
            summary.model_id,
            summary.config,
            summary.asset_version,
            summary.workflow_version,
        )
        if summary_key not in fact_run_keys:
            issues.append(
                GroupIssue(
                    reason_code="MISSING_CASES",
                    detail="summary run has no accepted case-level records",
                    task_set_id=summary.task_set_id,
                    evaluator_id=summary.evaluator_id,
                    model_id=summary.model_id,
                    config=summary.config,
                    source_path=summary.source_path,
                    line_number=summary.source_line,
                )
            )

    return sorted(
        issues,
        key=lambda issue: (
            issue.task_set_id,
            issue.evaluator_id,
            issue.model_id or "",
            issue.config or "",
            issue.reason_code,
            issue.detail,
            issue.source_path,
            issue.line_number,
        ),
    )


def _summary_anchor(runs: list[SummaryRun]) -> tuple[str, int]:
    return min((run.source_path, run.source_line) for run in runs)


def _fact_anchor(facts: list[Fact]) -> tuple[str, int]:
    return min((fact.source_path, fact.source_line) for fact in facts)


def _timestamp(now: datetime | None) -> str:
    value = now or datetime.now(UTC)
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def _compact_timestamp(now: datetime | None) -> str:
    value = now or datetime.now(UTC)
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
