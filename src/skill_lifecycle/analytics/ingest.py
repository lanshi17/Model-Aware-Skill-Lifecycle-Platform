"""Ingest evaluate summaries and JSONL case records into the analytics store."""

from __future__ import annotations

import json
import re
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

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
    SourceFile,
    SummaryRun,
)
from skill_lifecycle.analytics.store import AnalysisStore
from skill_lifecycle.analytics.validation import (
    ParsedCase,
    ParsedSummary,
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
            index._add_summary(summary)
        return index

    def _add_summary(self, summary: SummaryRun) -> None:
        scope = (summary.task_set_id, summary.evaluator_id)
        pair = (summary.old_model_id, summary.new_model_id)
        if pair[0] is not None or pair[1] is not None:
            self._add_pair(scope, summary, pair)
        if summary.old_model_id is not None:
            self.old_models.setdefault(scope, set()).add(summary.old_model_id)

    def _add_pair(
        self,
        scope: tuple[str, str],
        summary: SummaryRun,
        pair: tuple[str | None, str | None],
    ) -> None:
        self.pairs_by_scope.setdefault(scope, set()).add(pair)
        self.pairs_by_config.setdefault(
            (scope[0], scope[1], summary.config), set()
        ).add(pair)
        if summary.artifact_ref:
            self.pairs_by_artifact.setdefault(
                (
                    scope[0],
                    scope[1],
                    summary.config,
                    summary.artifact_ref,
                ),
                set(),
            ).add(pair)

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


@dataclass
class _ExistingIngestState:
    facts: dict[str, Fact]
    known_case_ids: set[tuple[str, str, str, str, str]]
    old_models: dict[tuple[str, str], set[str]]


def _discover_ingest_files(root: Path) -> list[Path]:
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
    return [
        path for path in discovered if path.suffix.lower() == ".json"
    ] + [path for path in discovered if path.suffix.lower() == ".jsonl"]


def _existing_ingest_state(store: AnalysisStore) -> _ExistingIngestState:
    # Load caches only after BEGIN IMMEDIATE acquires the write lock;
    # otherwise a concurrent first ingest could leave them stale.
    facts = {fact.natural_key: fact for fact in store.all_facts()}
    known_case_ids = {
        (
            fact.task_set_id,
            fact.evaluator_id,
            fact.model_id,
            fact.config,
            fact.case_id,
        )
        for fact in facts.values()
    }
    old_models: dict[tuple[str, str], set[str]] = {}
    for fact in facts.values():
        if fact.config == RunConfig.OLD_MODEL_OLD_SKILL.value:
            old_models.setdefault(
                (fact.task_set_id, fact.evaluator_id), set()
            ).add(fact.model_id)
    return _ExistingIngestState(
        facts=facts,
        known_case_ids=known_case_ids,
        old_models=old_models,
    )


def _skip_existing_file(
    *,
    path: Path,
    existing_file: SourceFile,
    batch_id: str,
    store: AnalysisStore,
) -> IngestCounts:
    if path.suffix.lower() == ".jsonl":
        counts = IngestCounts(
            total=existing_file.record_count,
            skipped=existing_file.record_count,
        )
    else:
        counts = IngestCounts(
            total=existing_file.summary_run_count,
            skipped=existing_file.summary_run_count,
        )
    store.record_batch_file(
        batch_id=batch_id,
        file_id=existing_file.file_id,
        status="skipped_unchanged",
        counts=counts,
    )
    return counts


@dataclass
class _IngestRunState:
    case_totals: _Counters = field(default_factory=_Counters)
    summary_totals: _Counters = field(default_factory=_Counters)
    files_skipped: int = 0
    summary_index: _SummaryIndex | None = None


def _process_ingest_file(
    *,
    root: Path,
    path: Path,
    store: AnalysisStore,
    batch_id: str,
    timestamp: str,
    existing: _ExistingIngestState,
    old_models_by_scope: dict[tuple[str, str], set[str]],
    state: _IngestRunState,
) -> None:
    relative = path.relative_to(root).as_posix()
    data = path.read_bytes()
    content_hash = sha256_bytes(data)
    existing_file = store.find_source_file(relative, content_hash)
    if existing_file is not None:
        state.files_skipped += 1
        counts = _skip_existing_file(
            path=path,
            existing_file=existing_file,
            batch_id=batch_id,
            store=store,
        )
        if path.suffix.lower() == ".jsonl":
            state.case_totals.add(counts)
        else:
            state.summary_totals.add(counts)
        return

    if path.suffix.lower() == ".jsonl":
        if state.summary_index is None:
            state.summary_index = _SummaryIndex.build(store.all_summaries())
        file_counts = _ingest_jsonl(
            path=path,
            relative=relative,
            data=data,
            content_hash=content_hash,
            store=store,
            batch_id=batch_id,
            timestamp=timestamp,
            directory_old_models=old_models_by_scope,
            summary_index=state.summary_index,
            existing_facts=existing.facts,
            known_case_ids=existing.known_case_ids,
            fact_old_models=existing.old_models,
        )
        state.case_totals.add(file_counts.snapshot())
        return

    file_counts = _ingest_summary_json(
        path=path,
        relative=relative,
        data=data,
        content_hash=content_hash,
        store=store,
        batch_id=batch_id,
        timestamp=timestamp,
    )
    state.summary_totals.add(file_counts.snapshot())


def _ingest_root(directory: Path | str) -> Path:
    root = Path(directory)
    if not root.is_dir():
        raise AnalyticsError(f"ingest directory {root} does not exist")
    return root


def _resolved_batch_id(batch_id: str | None, now: datetime | None) -> str:
    if batch_id:
        return batch_id
    return f"batch-{_compact_timestamp(now)}-{uuid.uuid4().hex[:8]}"


def _jsonl_paths(files: list[Path]) -> list[Path]:
    return [path for path in files if path.suffix.lower() == ".jsonl"]


def _run_ingest_batch(
    root: Path,
    files: list[Path],
    store: AnalysisStore,
    *,
    batch_id: str,
    timestamp: str,
    old_models_by_scope: dict[tuple[str, str], set[str]],
    state: _IngestRunState,
) -> int:
    with store.transaction():
        store.start_batch(
            batch_id=batch_id,
            started_at=timestamp,
            input_root=str(root.resolve()),
        )
        existing = _existing_ingest_state(store)
        for path in files:
            _process_ingest_file(
                root=root,
                path=path,
                store=store,
                batch_id=batch_id,
                timestamp=timestamp,
                existing=existing,
                old_models_by_scope=old_models_by_scope,
                state=state,
            )
        summaries = store.all_summaries()
        facts = store.all_facts()
        group_issues = _detect_group_issues(facts, summaries)
        store.replace_group_issues(
            group_issues, batch_id=batch_id, created_at=timestamp
        )
        store.finish_batch(
            batch_id,
            cases=state.case_totals.snapshot(),
            summaries=state.summary_totals.snapshot(),
        )
        return len(group_issues)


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
    root = _ingest_root(directory)
    timestamp = _timestamp(now)
    resolved_batch = _resolved_batch_id(batch_id, now)
    files = _discover_ingest_files(root)
    old_models_by_scope = _scan_old_models(_jsonl_paths(files))
    state = _IngestRunState()
    group_issues = _run_ingest_batch(
        root,
        files,
        store,
        batch_id=resolved_batch,
        timestamp=timestamp,
        old_models_by_scope=old_models_by_scope,
        state=state,
    )
    return IngestResult(
        batch_id=resolved_batch,
        case_records=state.case_totals.snapshot(),
        summary_runs=state.summary_totals.snapshot(),
        files_scanned=len(files),
        files_skipped=state.files_skipped,
        group_issues=group_issues,
    )


def _parse_json_object_line(line: str) -> dict[str, Any] | None:
    if not line.strip():
        return None
    try:
        raw: Any = json.loads(line)
    except ValueError:
        return None
    if not isinstance(raw, dict):
        return None
    return raw


def _nonempty_string(raw: dict[str, Any], key: str) -> str | None:
    value = raw.get(key)
    if isinstance(value, str) and value:
        return value
    return None


def _old_model_fields(
    raw: dict[str, Any],
) -> tuple[str, str, str] | None:
    task_set = _nonempty_string(raw, "task_set_id")
    evaluator = _nonempty_string(raw, "evaluator_id")
    model = _nonempty_string(raw, "model_id")
    if task_set is None or evaluator is None or model is None:
        return None
    return task_set, evaluator, model


def _old_model_entry(line: str) -> tuple[str, str, str] | None:
    raw = _parse_json_object_line(line)
    if raw is None:
        return None
    if raw.get("config") != RunConfig.OLD_MODEL_OLD_SKILL.value:
        return None
    return _old_model_fields(raw)


def _scan_old_models(paths: list[Path]) -> dict[tuple[str, str], set[str]]:
    """Pre-scan old-config models so file order cannot hide a mismatch."""
    result: dict[tuple[str, str], set[str]] = {}
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for line in text.splitlines():
            entry = _old_model_entry(line)
            if entry is None:
                continue
            task_set, evaluator, model = entry
            result.setdefault((task_set, evaluator), set()).add(model)
    return result


def _record_jsonl_parse_failure(
    *,
    relative: str,
    content_hash: str,
    store: AnalysisStore,
    batch_id: str,
    timestamp: str,
    exc: UnicodeDecodeError,
) -> _Counters:
    counters = _Counters()
    file_id = store.insert_source_file(
        relative_path=relative,
        content_hash=content_hash,
        kind="cases",
        line_count=1,
        record_count=1,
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


def _parse_jsonl_records(
    non_empty: list[tuple[int, str]],
) -> list[ParsedCase]:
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
    return prepared


def _consistency_issue(
    *,
    value: str,
    expected: str,
    field: str,
    reason_code: str,
) -> ValidationIssue | None:
    if value and value != expected:
        return ValidationIssue(
            reason_code,
            f"file uses {field} {expected!r}; this line uses {value!r}",
        )
    return None


def _append_consistency_issues(
    issues: list[ValidationIssue],
    values: dict[str, Any],
    *,
    expected_task_set: str | None,
    expected_evaluator: str | None,
) -> None:
    if expected_task_set is not None:
        task_set_issue = _consistency_issue(
            value=values["task_set_id"],
            expected=expected_task_set,
            field="task_set_id",
            reason_code="INCONSISTENT_TASK_SET",
        )
        if task_set_issue is not None:
            issues.append(task_set_issue)
    if expected_evaluator is not None:
        evaluator_issue = _consistency_issue(
            value=values["evaluator_id"],
            expected=expected_evaluator,
            field="evaluator_id",
            reason_code="INCONSISTENT_EVALUATOR",
        )
        if evaluator_issue is not None:
            issues.append(evaluator_issue)


def _validate_ingest_record(
    record: ParsedCase,
    *,
    expected_task_set: str | None,
    expected_evaluator: str | None,
    local_old_models: set[str],
    directory_old_models: dict[tuple[str, str], set[str]],
    fact_old_models: dict[tuple[str, str], set[str]],
    summary_index: _SummaryIndex,
) -> list[ValidationIssue]:
    issues = list(record.issues)
    values = record.values
    if values is None:
        return issues
    _append_consistency_issues(
        issues,
        values,
        expected_task_set=expected_task_set,
        expected_evaluator=expected_evaluator,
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
    return issues


def _add_duplicate_in_batch(
    *,
    store: AnalysisStore,
    counters: _Counters,
    batch_id: str,
    existing: Fact,
    record: ParsedCase,
    relative: str,
    timestamp: str,
) -> None:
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
    issues = [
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
        issues=issues,
        record=record,
        relative=relative,
        timestamp=timestamp,
    )


def _handle_existing_fact(
    *,
    store: AnalysisStore,
    counters: _Counters,
    batch_id: str,
    existing: Fact,
    record: ParsedCase,
    relative: str,
    timestamp: str,
) -> None:
    if existing.payload_hash == record.payload_hash:
        counters.skipped += 1
        return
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


def _add_duplicate_case_id(
    *,
    store: AnalysisStore,
    counters: _Counters,
    batch_id: str,
    record: ParsedCase,
    relative: str,
    timestamp: str,
) -> None:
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


def _insert_case_source_file(
    *,
    store: AnalysisStore,
    relative: str,
    content_hash: str,
    line_count: int,
    record_count: int,
    batch_id: str,
    timestamp: str,
) -> int:
    return store.insert_source_file(
        relative_path=relative,
        content_hash=content_hash,
        kind="cases",
        line_count=line_count,
        record_count=record_count,
        summary_run_count=0,
        batch_id=batch_id,
        seen_at=timestamp,
    )


def _jsonl_context(
    prepared: list[ParsedCase],
) -> tuple[str | None, str | None, set[str]]:
    expected_task_set = _majority_string(prepared, "task_set_id")
    expected_evaluator = _majority_string(prepared, "evaluator_id")
    local_old_models = {
        record.values["model_id"]
        for record in prepared
        if record.values is not None
        and record.values["config"] == RunConfig.OLD_MODEL_OLD_SKILL.value
    }
    return expected_task_set, expected_evaluator, local_old_models


def _case_keys(
    values: dict[str, Any],
) -> tuple[str, tuple[str, str, str, str, str]]:
    natural_key = case_natural_key(
        task_set_id=values["task_set_id"],
        evaluator_id=values["evaluator_id"],
        model_id=values["model_id"],
        config=values["config"],
        asset_version=values["asset_version"],
        workflow_version=values["workflow_version"],
        case_id=values["case_id"],
    )
    case_scope = (
        values["task_set_id"],
        values["evaluator_id"],
        values["model_id"],
        values["config"],
        values["case_id"],
    )
    return natural_key, case_scope


def _handle_duplicate_case(
    *,
    store: AnalysisStore,
    counters: _Counters,
    batch_id: str,
    timestamp: str,
    relative: str,
    record: ParsedCase,
    natural_key: str,
    case_scope: tuple[str, str, str, str, str],
    existing: Fact | None,
    inserted_this_batch: set[str],
    known_case_ids: set[tuple[str, str, str, str, str]],
) -> bool:
    if natural_key in inserted_this_batch and existing is not None:
        _add_duplicate_in_batch(
            store=store,
            counters=counters,
            batch_id=batch_id,
            existing=existing,
            record=record,
            relative=relative,
            timestamp=timestamp,
        )
        return True
    if existing is not None:
        _handle_existing_fact(
            store=store,
            counters=counters,
            batch_id=batch_id,
            existing=existing,
            record=record,
            relative=relative,
            timestamp=timestamp,
        )
        return True
    if case_scope in known_case_ids:
        _add_duplicate_case_id(
            store=store,
            counters=counters,
            batch_id=batch_id,
            record=record,
            relative=relative,
            timestamp=timestamp,
        )
        return True
    return False


def _insert_case_fact(
    *,
    store: AnalysisStore,
    counters: _Counters,
    batch_id: str,
    timestamp: str,
    file_id: int,
    record: ParsedCase,
    values: dict[str, Any],
    natural_key: str,
    case_scope: tuple[str, str, str, str, str],
    existing_facts: dict[str, Fact],
    inserted_this_batch: set[str],
    known_case_ids: set[tuple[str, str, str, str, str]],
    fact_old_models: dict[tuple[str, str], set[str]],
) -> None:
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


def _ingest_jsonl_record(
    *,
    record: ParsedCase,
    store: AnalysisStore,
    counters: _Counters,
    batch_id: str,
    timestamp: str,
    relative: str,
    file_id: int,
    expected_task_set: str | None,
    expected_evaluator: str | None,
    local_old_models: set[str],
    directory_old_models: dict[tuple[str, str], set[str]],
    summary_index: _SummaryIndex,
    existing_facts: dict[str, Fact],
    known_case_ids: set[tuple[str, str, str, str, str]],
    inserted_this_batch: set[str],
    fact_old_models: dict[tuple[str, str], set[str]],
) -> None:
    counters.total += 1
    issues = _validate_ingest_record(
        record,
        expected_task_set=expected_task_set,
        expected_evaluator=expected_evaluator,
        local_old_models=local_old_models,
        directory_old_models=directory_old_models,
        fact_old_models=fact_old_models,
        summary_index=summary_index,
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
        return
    values = record.values
    assert values is not None
    natural_key, case_scope = _case_keys(values)
    existing = existing_facts.get(natural_key)
    if _handle_duplicate_case(
        store=store,
        counters=counters,
        batch_id=batch_id,
        timestamp=timestamp,
        relative=relative,
        record=record,
        natural_key=natural_key,
        case_scope=case_scope,
        existing=existing,
        inserted_this_batch=inserted_this_batch,
        known_case_ids=known_case_ids,
    ):
        return
    _insert_case_fact(
        store=store,
        counters=counters,
        batch_id=batch_id,
        timestamp=timestamp,
        file_id=file_id,
        record=record,
        values=values,
        natural_key=natural_key,
        case_scope=case_scope,
        existing_facts=existing_facts,
        inserted_this_batch=inserted_this_batch,
        known_case_ids=known_case_ids,
        fact_old_models=fact_old_models,
    )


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
        return _record_jsonl_parse_failure(
            relative=relative,
            content_hash=content_hash,
            store=store,
            batch_id=batch_id,
            timestamp=timestamp,
            exc=exc,
        )

    lines = text.splitlines()
    non_empty = [
        (number, line)
        for number, line in enumerate(lines, start=1)
        if line.strip()
    ]
    file_id = _insert_case_source_file(
        store=store,
        relative=relative,
        content_hash=content_hash,
        line_count=len(lines),
        record_count=len(non_empty),
        batch_id=batch_id,
        timestamp=timestamp,
    )
    prepared = _parse_jsonl_records(non_empty)
    expected_task_set, expected_evaluator, local_old_models = _jsonl_context(
        prepared
    )
    inserted_this_batch: set[str] = set()
    for record in prepared:
        _ingest_jsonl_record(
            record=record,
            store=store,
            counters=counters,
            batch_id=batch_id,
            timestamp=timestamp,
            relative=relative,
            file_id=file_id,
            expected_task_set=expected_task_set,
            expected_evaluator=expected_evaluator,
            local_old_models=local_old_models,
            directory_old_models=directory_old_models,
            summary_index=summary_index,
            existing_facts=existing_facts,
            known_case_ids=known_case_ids,
            inserted_this_batch=inserted_this_batch,
            fact_old_models=fact_old_models,
        )
    store.record_batch_file(
        batch_id=batch_id,
        file_id=file_id,
        status="processed",
        counts=counters.snapshot(),
    )
    return counters


def _insert_summary_file(
    *,
    store: AnalysisStore,
    relative: str,
    content_hash: str,
    kind: str,
    line_count: int,
    summary_run_count: int,
    batch_id: str,
    timestamp: str,
) -> int:
    return store.insert_source_file(
        relative_path=relative,
        content_hash=content_hash,
        kind=kind,
        line_count=line_count,
        record_count=0,
        summary_run_count=summary_run_count,
        batch_id=batch_id,
        seen_at=timestamp,
    )


def _summary_file_failure(
    *,
    store: AnalysisStore,
    relative: str,
    content_hash: str,
    batch_id: str,
    timestamp: str,
    line_count: int,
    reason_code: str,
    detail: str,
    record_json: str | None,
) -> _Counters:
    counters = _Counters(total=1, quarantined=1)
    file_id = _insert_summary_file(
        store=store,
        relative=relative,
        content_hash=content_hash,
        kind="summary",
        line_count=line_count,
        summary_run_count=1,
        batch_id=batch_id,
        timestamp=timestamp,
    )
    store.add_quarantine(
        batch_id=batch_id,
        category="quarantined",
        reason_code=reason_code,
        detail=detail,
        source_path=relative,
        line_number=1,
        record_json=record_json,
        created_at=timestamp,
    )
    store.record_batch_file(
        batch_id=batch_id,
        file_id=file_id,
        status="processed",
        counts=counters.snapshot(),
    )
    return counters


def _record_ignored_summary_file(
    *,
    store: AnalysisStore,
    relative: str,
    content_hash: str,
    batch_id: str,
    timestamp: str,
    line_count: int,
) -> None:
    _insert_summary_file(
        store=store,
        relative=relative,
        content_hash=content_hash,
        kind="ignored_json",
        line_count=line_count,
        summary_run_count=0,
        batch_id=batch_id,
        timestamp=timestamp,
    )


def _store_invalid_parsed_summary(
    *,
    store: AnalysisStore,
    existing: SummaryRun | None,
    natural_key: str,
    values: dict[str, Any],
    parsed: ParsedSummary,
    raw_run: dict[str, Any],
    file_id: int,
    line_number: int,
    batch_id: str,
    timestamp: str,
) -> None:
    if existing is not None:
        return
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


def _handle_existing_summary(
    *,
    store: AnalysisStore,
    existing: SummaryRun,
    parsed: ParsedSummary,
    raw_run: dict[str, Any],
    identity: dict[str, str | None],
    relative: str,
    line_number: int,
    batch_id: str,
    timestamp: str,
    counters: _Counters,
) -> None:
    if existing.payload_hash == parsed.payload_hash:
        counters.skipped += 1
        return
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


_INVALID_SUMMARY_ISSUE = ValidationIssue(
    "INVALID_SUMMARY",
    "summary run cannot be stored",
)


def _record_summary_not_object(
    *,
    store: AnalysisStore,
    raw_run: Any,
    batch_id: str,
    timestamp: str,
    relative: str,
    line_number: int,
) -> None:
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


def _summary_natural_key(values: dict[str, Any]) -> str:
    return summary_natural_key(
        task_set_id=values["task_set_id"],
        evaluator_id=values["evaluator_id"],
        model_id=values["model_id"],
        config=values["config"],
        asset_version=values["asset_version"],
        workflow_version=values["workflow_version"],
    )


def _insert_valid_summary(
    *,
    store: AnalysisStore,
    natural_key: str,
    values: dict[str, Any],
    parsed: ParsedSummary,
    raw_run: dict[str, Any],
    file_id: int,
    line_number: int,
    batch_id: str,
    timestamp: str,
) -> None:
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


def _record_summary_quarantine(
    *,
    counters: _Counters,
    store: AnalysisStore,
    batch_id: str,
    issues: tuple[ValidationIssue, ...] | list[ValidationIssue],
    raw_run: dict[str, Any],
    relative: str,
    line_number: int,
    timestamp: str,
) -> None:
    counters.quarantined += 1
    _add_summary_issues(
        store=store,
        batch_id=batch_id,
        issues=issues,
        raw_run=raw_run,
        relative=relative,
        line_number=line_number,
        timestamp=timestamp,
    )


def _store_parsed_summary(
    *,
    parsed: ParsedSummary,
    values: dict[str, Any],
    raw_run: dict[str, Any],
    store: AnalysisStore,
    batch_id: str,
    timestamp: str,
    relative: str,
    file_id: int,
    line_number: int,
    identity: dict[str, str | None],
    counters: _Counters,
) -> None:
    natural_key = _summary_natural_key(values)
    existing = store.summary_by_key(natural_key)
    if parsed.issues:
        _store_invalid_parsed_summary(
            store=store,
            existing=existing,
            natural_key=natural_key,
            values=values,
            parsed=parsed,
            raw_run=raw_run,
            file_id=file_id,
            line_number=line_number,
            batch_id=batch_id,
            timestamp=timestamp,
        )
        _record_summary_quarantine(
            counters=counters,
            store=store,
            batch_id=batch_id,
            issues=parsed.issues,
            raw_run=raw_run,
            relative=relative,
            line_number=line_number,
            timestamp=timestamp,
        )
        return
    if existing is not None:
        _handle_existing_summary(
            store=store,
            existing=existing,
            parsed=parsed,
            raw_run=raw_run,
            identity=identity,
            relative=relative,
            line_number=line_number,
            batch_id=batch_id,
            timestamp=timestamp,
            counters=counters,
        )
        return
    _insert_valid_summary(
        store=store,
        natural_key=natural_key,
        values=values,
        parsed=parsed,
        raw_run=raw_run,
        file_id=file_id,
        line_number=line_number,
        batch_id=batch_id,
        timestamp=timestamp,
    )
    counters.accepted += 1


def _process_summary_record(
    *,
    parsed: ParsedSummary,
    raw_run: dict[str, Any],
    store: AnalysisStore,
    batch_id: str,
    timestamp: str,
    relative: str,
    file_id: int,
    line_number: int,
    expected_task_set: str | None,
    expected_evaluator: str | None,
    old_model: str | None,
    new_model: str | None,
    counters: _Counters,
) -> None:
    identity = _summary_identity(raw_run)
    context_issues = _summary_context_issues(
        raw_run,
        expected_task_set=expected_task_set,
        expected_evaluator=expected_evaluator,
        old_model=old_model,
        new_model=new_model,
    )
    if context_issues:
        _record_summary_quarantine(
            counters=counters,
            store=store,
            batch_id=batch_id,
            issues=(*parsed.issues, *context_issues),
            raw_run=raw_run,
            relative=relative,
            line_number=line_number,
            timestamp=timestamp,
        )
        return
    if not parsed.storable or parsed.values is None:
        _record_summary_quarantine(
            counters=counters,
            store=store,
            batch_id=batch_id,
            issues=parsed.issues or (_INVALID_SUMMARY_ISSUE,),
            raw_run=raw_run,
            relative=relative,
            line_number=line_number,
            timestamp=timestamp,
        )
        return
    _store_parsed_summary(
        parsed=parsed,
        values=parsed.values,
        raw_run=raw_run,
        store=store,
        batch_id=batch_id,
        timestamp=timestamp,
        relative=relative,
        file_id=file_id,
        line_number=line_number,
        identity=identity,
        counters=counters,
    )


def _ingest_summary_run(
    *,
    raw_run: Any,
    line_number: int,
    store: AnalysisStore,
    batch_id: str,
    timestamp: str,
    relative: str,
    file_id: int,
    expected_task_set: str | None,
    expected_evaluator: str | None,
    old_model: str | None,
    new_model: str | None,
    counters: _Counters,
) -> None:
    counters.total += 1
    if not isinstance(raw_run, dict):
        counters.quarantined += 1
        _record_summary_not_object(
            store=store,
            raw_run=raw_run,
            batch_id=batch_id,
            timestamp=timestamp,
            relative=relative,
            line_number=line_number,
        )
        return
    parsed = parse_summary_run(
        raw_run,
        old_model_id=old_model,
        new_model_id=new_model,
    )
    _process_summary_record(
        parsed=parsed,
        raw_run=raw_run,
        store=store,
        batch_id=batch_id,
        timestamp=timestamp,
        relative=relative,
        file_id=file_id,
        line_number=line_number,
        expected_task_set=expected_task_set,
        expected_evaluator=expected_evaluator,
        old_model=old_model,
        new_model=new_model,
        counters=counters,
    )


def _decode_summary_json(data: bytes) -> tuple[str, Any] | Exception:
    try:
        text = data.decode("utf-8")
        payload: Any = json.loads(text)
    except (UnicodeDecodeError, ValueError) as exc:
        return exc
    return text, payload


def _extract_summary_for_ingest(
    payload: Any,
) -> tuple[_SummaryPayload | None, str | None]:
    try:
        return _extract_summary(payload), None
    except AnalyticsError as exc:
        return None, str(exc)


def _ingest_summary_runs(
    *,
    extracted: _SummaryPayload,
    text: str,
    relative: str,
    content_hash: str,
    store: AnalysisStore,
    batch_id: str,
    timestamp: str,
    counters: _Counters,
) -> _Counters:
    runs = extracted.runs
    line_count = len(text.splitlines())
    line_numbers = _config_line_numbers(text)
    file_id = _insert_summary_file(
        store=store,
        relative=relative,
        content_hash=content_hash,
        kind="summary",
        line_count=line_count,
        summary_run_count=len(runs),
        batch_id=batch_id,
        timestamp=timestamp,
    )
    expected_task_set = _majority_raw_string(runs, "task_set_id")
    expected_evaluator = _majority_raw_string(runs, "evaluator_id")
    old_model, new_model = _comparison_models(extracted, runs)
    for index, raw_run in enumerate(runs):
        line_number = line_numbers[index] if index < len(line_numbers) else 1
        _ingest_summary_run(
            raw_run=raw_run,
            line_number=line_number,
            store=store,
            batch_id=batch_id,
            timestamp=timestamp,
            relative=relative,
            file_id=file_id,
            expected_task_set=expected_task_set,
            expected_evaluator=expected_evaluator,
            old_model=old_model,
            new_model=new_model,
            counters=counters,
        )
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
    decoded = _decode_summary_json(data)
    if isinstance(decoded, Exception):
        return _summary_file_failure(
            store=store,
            relative=relative,
            content_hash=content_hash,
            batch_id=batch_id,
            timestamp=timestamp,
            line_count=1,
            reason_code="SUMMARY_PARSE_ERROR",
            detail=f"summary JSON cannot be parsed: {decoded}",
            record_json=None,
        )
    text, payload = decoded
    extracted, invalid_detail = _extract_summary_for_ingest(payload)
    if invalid_detail is not None:
        return _summary_file_failure(
            store=store,
            relative=relative,
            content_hash=content_hash,
            batch_id=batch_id,
            timestamp=timestamp,
            line_count=len(text.splitlines()),
            reason_code="SUMMARY_INVALID",
            detail=invalid_detail,
            record_json=canonical_json(payload),
        )
    if extracted is None:
        _record_ignored_summary_file(
            store=store,
            relative=relative,
            content_hash=content_hash,
            batch_id=batch_id,
            timestamp=timestamp,
            line_count=len(text.splitlines()),
        )
        return counters
    return _ingest_summary_runs(
        extracted=extracted,
        text=text,
        relative=relative,
        content_hash=content_hash,
        store=store,
        batch_id=batch_id,
        timestamp=timestamp,
        counters=counters,
    )


def _summary_dict_comparison(
    payload: dict[str, Any],
) -> tuple[bool, Any]:
    if "comparison" in payload:
        return True, payload["comparison"]
    if "runs" in payload:
        return True, payload
    return False, None


def _summary_comparison(payload: Any) -> tuple[bool, Any]:
    if isinstance(payload, dict):
        return _summary_dict_comparison(payload)
    if isinstance(payload, list):
        return True, {"runs": payload}
    return False, None


def _summary_model_ids(
    comparison: dict[str, Any],
) -> tuple[str | None, str | None]:
    old_model = comparison.get("old_model_id")
    new_model = comparison.get("new_model_id")
    return (
        old_model if isinstance(old_model, str) else None,
        new_model if isinstance(new_model, str) else None,
    )


def _extract_summary(payload: Any) -> _SummaryPayload | None:
    handled, comparison = _summary_comparison(payload)
    if not handled:
        return None
    if not isinstance(comparison, dict):
        raise AnalyticsError("evaluate summary 'comparison' must be an object")
    runs = comparison.get("runs")
    if not isinstance(runs, list):
        raise AnalyticsError("evaluate summary must contain a 'runs' list")
    old_model, new_model = _summary_model_ids(comparison)
    return _SummaryPayload(
        runs=tuple(runs),
        old_model_id=old_model,
        new_model_id=new_model,
    )


def _accepted_run_model(raw: Any, configs: set[str]) -> str | None:
    if not isinstance(raw, dict):
        return None
    if raw.get("config") not in configs:
        return None
    model = raw.get("model_id")
    if isinstance(model, str) and model.strip():
        return model
    return None


def _run_models(runs: tuple[Any, ...], configs: set[str]) -> set[str]:
    models: set[str] = set()
    for raw in runs:
        model = _accepted_run_model(raw, configs)
        if model is not None:
            models.add(model)
    return models


def _single_run_model(
    runs: tuple[Any, ...], configs: set[str]
) -> str | None:
    models = _run_models(runs, configs)
    if len(models) == 1:
        return next(iter(models))
    return None


def _comparison_models(
    payload: _SummaryPayload, runs: tuple[Any, ...]
) -> tuple[str | None, str | None]:
    old_model = payload.old_model_id
    new_model = payload.new_model_id
    if old_model is None:
        old_model = _single_run_model(
            runs, {RunConfig.OLD_MODEL_OLD_SKILL.value}
        )
    if new_model is None:
        new_model = _single_run_model(
            runs, {config.value for config in NEW_MODEL_CONFIGS}
        )
    return old_model, new_model


def _task_set_context_issue(
    raw_run: dict[str, Any], expected: str | None
) -> ValidationIssue | None:
    task_set = raw_run.get("task_set_id")
    if (
        expected is None
        or not isinstance(task_set, str)
        or not task_set
        or task_set == expected
    ):
        return None
    return ValidationIssue(
        "INCONSISTENT_TASK_SET",
        f"summary uses task_set_id {expected!r}; this run uses {task_set!r}",
    )


def _evaluator_context_issue(
    raw_run: dict[str, Any], expected: str | None
) -> ValidationIssue | None:
    evaluator = raw_run.get("evaluator_id")
    if (
        expected is None
        or not isinstance(evaluator, str)
        or not evaluator
        or evaluator == expected
    ):
        return None
    return ValidationIssue(
        "INCONSISTENT_EVALUATOR",
        f"summary uses evaluator_id {expected!r}; this run uses {evaluator!r}",
    )


def _old_model_context_issues(
    config: str, model: str, old_model: str | None
) -> list[ValidationIssue]:
    if old_model is not None and model != old_model:
        return [
            ValidationIssue(
                "MODEL_CONFIG_MISMATCH",
                f"{config} requires old model {old_model!r}, got {model!r}",
            )
        ]
    return []


def _new_model_context_issues(
    config: str,
    model: str,
    old_model: str | None,
    new_model: str | None,
) -> list[ValidationIssue]:
    if old_model is not None and model == old_model and old_model != new_model:
        return [
            ValidationIssue(
                "MODEL_CONFIG_MISMATCH",
                f"old model {model!r} is only allowed in old-model+old-skill",
            )
        ]
    if new_model is not None and model != new_model:
        return [
            ValidationIssue(
                "MODEL_CONFIG_MISMATCH",
                f"{config} requires new model {new_model!r}, got {model!r}",
            )
        ]
    return []


def _model_config_context_issues(
    config: str,
    model: str,
    *,
    old_model: str | None,
    new_model: str | None,
) -> list[ValidationIssue]:
    if config == RunConfig.OLD_MODEL_OLD_SKILL.value:
        return _old_model_context_issues(config, model, old_model)
    if config not in {item.value for item in NEW_MODEL_CONFIGS}:
        return []
    return _new_model_context_issues(config, model, old_model, new_model)


def _summary_context_issues(
    raw_run: dict[str, Any],
    *,
    expected_task_set: str | None,
    expected_evaluator: str | None,
    old_model: str | None,
    new_model: str | None,
) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    task_issue = _task_set_context_issue(raw_run, expected_task_set)
    if task_issue is not None:
        issues.append(task_issue)
    evaluator_issue = _evaluator_context_issue(raw_run, expected_evaluator)
    if evaluator_issue is not None:
        issues.append(evaluator_issue)

    config = raw_run.get("config")
    model = raw_run.get("model_id")
    if not isinstance(config, str) or not isinstance(model, str) or not model:
        return issues
    issues.extend(
        _model_config_context_issues(
            config,
            model,
            old_model=old_model,
            new_model=new_model,
        )
    )
    return issues


def _majority_string(prepared: list[ParsedCase], field: str) -> str | None:
    return _majority_raw_string(
        tuple(record.raw for record in prepared if record.raw is not None), field
    )


def _raw_string_values(runs: tuple[Any, ...], field: str) -> list[str]:
    values: list[str] = []
    for raw in runs:
        if not isinstance(raw, dict):
            continue
        value = raw.get(field)
        if isinstance(value, str) and value.strip():
            values.append(value)
    return values


def _most_common_value(values: list[str]) -> str | None:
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


def _majority_raw_string(runs: tuple[Any, ...], field: str) -> str | None:
    return _most_common_value(_raw_string_values(runs, field))


def _resolve_config_models(
    values: dict[str, Any],
    summary_index: _SummaryIndex,
) -> tuple[str | None, str | None]:
    old_model = values.get("old_model_id")
    new_model = values.get("new_model_id")
    if old_model is None or new_model is None:
        summary_old, summary_new = summary_index.models_for(values)
        if old_model is None:
            old_model = summary_old
        if new_model is None:
            new_model = summary_new
    return old_model, new_model


def _unknown_old_model_issue(
    model: str,
    old_model: str | None,
    known_old_models: set[str],
) -> ValidationIssue | None:
    old_models = set(known_old_models)
    if old_model is not None:
        old_models.add(old_model)
    if len(old_models) == 1 and model == next(iter(old_models)):
        return ValidationIssue(
            "MODEL_CONFIG_MISMATCH",
            f"old model {model!r} is only allowed in old-model+old-skill",
        )
    return None


def _old_model_config_issues(
    config: str, model: str, old_model: str | None
) -> list[ValidationIssue]:
    if old_model is not None and model != old_model:
        return [
            ValidationIssue(
                "MODEL_CONFIG_MISMATCH",
                f"{config} requires old model {old_model!r}, got {model!r}",
            )
        ]
    return []


def _new_model_config_issues(
    config: str,
    model: str,
    old_model: str | None,
    new_model: str | None,
    known_old_models: set[str],
) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    if new_model is not None and model != new_model:
        issues.append(
            ValidationIssue(
                "MODEL_CONFIG_MISMATCH",
                f"{config} requires new model {new_model!r}, got {model!r}",
            )
        )
    if new_model is None:
        issue = _unknown_old_model_issue(model, old_model, known_old_models)
        if issue is not None:
            issues.append(issue)
    return issues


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
    old_model, new_model = _resolve_config_models(values, summary_index)
    if config == RunConfig.OLD_MODEL_OLD_SKILL.value:
        return _old_model_config_issues(config, model, old_model)
    return _new_model_config_issues(
        config, model, old_model, new_model, known_old_models
    )


def _case_issue_value(record: ParsedCase, field: str) -> str | None:
    values = record.values or {}
    value = values.get(field)
    if value:
        return cast(str, value)
    return _raw_string(record.raw, field)


def _case_issue_identity(record: ParsedCase) -> dict[str, str | None]:
    return {
        "task_set_id": _case_issue_value(record, "task_set_id"),
        "evaluator_id": _case_issue_value(record, "evaluator_id"),
        "model_id": _case_issue_value(record, "model_id"),
        "config": _case_issue_value(record, "config"),
        "case_id": _case_issue_value(record, "case_id"),
    }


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
    identity = _case_issue_identity(record)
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
            **identity,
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


def _summary_group_scopes(
    summaries: tuple[SummaryRun, ...],
) -> dict[tuple[str, str, str], list[SummaryRun]]:
    summary_scopes: dict[tuple[str, str, str], list[SummaryRun]] = {}
    for summary in summaries:
        model = summary.new_model_id or summary.model_id
        scope_key = (summary.task_set_id, summary.evaluator_id, model)
        summary_scopes.setdefault(scope_key, []).append(summary)
    return summary_scopes


def _apply_summary_scope_issues(
    accumulator: _IssueAccumulator,
    *,
    task_set: str,
    evaluator: str,
    model: str,
    runs: list[SummaryRun],
) -> None:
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


def _collect_summary_group_issues(
    accumulator: _IssueAccumulator,
    summaries: tuple[SummaryRun, ...],
) -> None:
    for (task_set, evaluator, model), runs in _summary_group_scopes(
        summaries
    ).items():
        _apply_summary_scope_issues(
            accumulator,
            task_set=task_set,
            evaluator=evaluator,
            model=model,
            runs=runs,
        )


def _fact_group_scopes(
    facts: tuple[Fact, ...],
) -> dict[tuple[str, str, str], list[Fact]]:
    fact_scopes: dict[tuple[str, str, str], list[Fact]] = {}
    for fact in facts:
        if fact.config in NEW_MODEL_CONFIGS:
            scope_key = (fact.task_set_id, fact.evaluator_id, fact.model_id)
            fact_scopes.setdefault(scope_key, []).append(fact)
    return fact_scopes


def _anchor_missing_baseline(
    accumulator: _IssueAccumulator,
    *,
    task_set: str,
    evaluator: str,
    model: str,
    present: set[str],
    scope_facts: list[Fact],
    anchor: tuple[str, int],
) -> None:
    if (
        RunConfig.NEW_NO_SKILL.value not in present
        and any(
            fact.config != RunConfig.NEW_NO_SKILL.value for fact in scope_facts
        )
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


def _apply_fact_scope_issues(
    accumulator: _IssueAccumulator,
    *,
    task_set: str,
    evaluator: str,
    model: str,
    scope_facts: list[Fact],
) -> None:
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
    _anchor_missing_baseline(
        accumulator,
        task_set=task_set,
        evaluator=evaluator,
        model=model,
        present=present,
        scope_facts=scope_facts,
        anchor=anchor,
    )


def _collect_fact_group_issues(
    accumulator: _IssueAccumulator,
    facts: tuple[Fact, ...],
) -> None:
    for (task_set, evaluator, model), scope_facts in _fact_group_scopes(
        facts
    ).items():
        _apply_fact_scope_issues(
            accumulator,
            task_set=task_set,
            evaluator=evaluator,
            model=model,
            scope_facts=scope_facts,
        )


def _missing_config_group_issues(
    accumulator: _IssueAccumulator,
) -> list[GroupIssue]:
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
    return issues


def _anchored_group_issues(
    accumulator: _IssueAccumulator,
) -> list[GroupIssue]:
    issues: list[GroupIssue] = []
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
    return issues


def _missing_case_group_issues(
    facts: tuple[Fact, ...],
    summaries: tuple[SummaryRun, ...],
) -> list[GroupIssue]:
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
    issues: list[GroupIssue] = []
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
    return issues


def _detect_group_issues(
    facts: tuple[Fact, ...], summaries: tuple[SummaryRun, ...]
) -> list[GroupIssue]:
    accumulator = _IssueAccumulator()
    _collect_summary_group_issues(accumulator, summaries)
    _collect_fact_group_issues(accumulator, facts)
    issues = _missing_config_group_issues(accumulator)
    issues.extend(_anchored_group_issues(accumulator))
    issues.extend(_missing_case_group_issues(facts, summaries))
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
