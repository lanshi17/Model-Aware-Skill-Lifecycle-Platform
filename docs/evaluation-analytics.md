# Evaluation Records, Ingestion, and Upgrade Analysis

This document describes the minimal evaluation closed loop added to the
platform:

```text
evaluate --records-dir
        -> JSONL case records + evaluate summary JSON
        -> ingest (SQLite facts / source hashes / batches / quarantine)
        -> report (recomputed metrics / cluster bootstrap / Markdown + CSV)
```

It does **not** change `ReleaseState`, release pointers, candidate approval,
or rollback semantics, and it does not migrate the existing metadata registry.
The analysis tables can live in a separate database (default
`.skill-lifecycle/analysis.db`) or alongside the registry tables.

## 1. Evaluate case records

```bash
uv run skill-lifecycle evaluate ... \
  --records-dir artifacts/eval-records \
  --run-id optional-run-name
```

Records are written to:

```text
<records-dir>/<run-id>/<config>.jsonl
```

There is one file per `RunConfig`; `<run-id>` is a UTC timestamp plus a random
suffix when `--run-id` is omitted. Every line contains at least:

- `task_set_id`, `evaluator_id`, `model_id`, `config`
- `asset_version`, `workflow_version` (JSON `null` when not applicable)
- `case_id`
- `success`, `quality`, `cost_usd`, `latency_ms`
- `tool_calls`, `human_interventions`
- `regression`, `safety_violation`, `trace_ref`

The writer also records `artifact_ref`, `run_id`, `comparison_id`,
`old_model_id`, and `new_model_id` for model/config validation. Without
`--records-dir`, no JSONL is written, the evaluate JSON payload keeps exactly
the existing `comparison` and `traces` keys, and the table/output/exit behavior
is unchanged.

### Optional trace payload persistence

```bash
uv run skill-lifecycle evaluate ... --trace-dir artifacts/traces
```

A harness outcome may include an optional JSON object `trace_payload` next to
its `trace_ref`. With `--trace-dir`, each payload is written atomically as
canonical sorted JSON at `<trace-dir>/<trace_ref>.json` through the injectable
`TraceStore` interface; case records and evaluation summaries still contain only
`trace_ref`. Without `--trace-dir`, payloads are not written and only trace
references are captured. Trace refs must be relative `/`-separated locators with
no empty, `.`, or `..` segments, and re-saving a ref with different content is
rejected instead of overwriting the first payload.

## 2. Ingestion and storage model

```bash
uv run skill-lifecycle ingest INPUT_DIR \
  --database artifacts/eval.db \
  [--batch-id BATCH] [--json]
```

`INPUT_DIR` is scanned recursively for `*.jsonl` and `*.json`. JSONL files are
case records. JSON files are accepted when they contain an evaluate
`comparison.runs` object, a `runs` list, or a bare list of summary runs;
unrelated JSON objects are recorded as ignored input and do not produce
quarantine rows. Malformed JSON that is not parseable is quarantined as a
summary parse failure.

### Tables

- `ingest_batch`: one row per invocation and the four-way count totals.
- `source_file`: relative path, SHA-256 of the **file bytes**, kind, physical
  line count, non-empty case-record count, summary-run count, and first batch.
  The unique key is `(relative_path, content_hash)`.
- `batch_file`: per-batch/per-file status and counts.
- `case_fact`: immutable accepted case rows, outcome payload hash and raw
  payload, source file/line, and first ingest batch.
- `summary_run`: evaluate summary metrics (including invalid-but-parseable
  values for audit), source file/line, validity, and first batch.
- `quarantine_issue`: row-level problems, conflicts, and current group-level
  issues. Multiple reason codes for one input line produce multiple SQLite
  rows; all rows share the same source file and line. `quarantine.csv`
  collapses them into one row per isolated source record, while
  `group-issues.csv` contains current group-level findings.
- `schema_version`: one row with the current analysis schema version
  (`2` for this implementation).
- `schema_migration`: `(from_version, to_version, applied_at)` audit history.

Indexes cover the analysis triple `(task_set_id, model_id, config)`,
`(model_id, config)` for cross-model pairing, evaluator scope, case id, source
batch, and quarantine reason/source. The compatibility views `quarantine` and
`case_records` expose the same rows with a `source_file` alias for
`source_path`.

### Schema versions and v1→v2 migration

Opening a database always performs version detection and migration inside
`BEGIN IMMEDIATE`:

- **Metadata-only registry DB**: a database containing `skills`, `workflows`,
  and/or `model_profiles` but no analysis tables is left untouched. The full
  v2 analysis schema is created in one transaction and `schema_version` is set
  to 2. Existing payloads and release pointers are not read, rewritten, or
  migrated.
- **Legacy analytics v1**: the initial analytics schema had no
  `schema_version` table. If any legacy analysis table exists, the store
  creates the version row at 1 and applies the v1→v2 migration:
  `schema_migration` plus `(model_id, config)` and related cross-model indexes.
- **Version 1 with a version row**: the same migration is applied directly.
- **Version 2**: no DDL migration is needed. A version newer than 2 is rejected
  rather than downgraded.

Before changing a non-empty old database, the store writes a consistent
SQLite backup named `<database>.pre-v2.bak` (a timestamped suffix is added if
that path already exists). The backup covers metadata-only registries and v1
analytics DBs alike. A brand-new empty DB does not need a backup.

Every migration runs transactionally. If any statement fails, the transaction
rolls back, including newly created version/audit tables and indexes; no
half-migrated state is committed. The original database remains at its prior
version and the pre-migration backup remains available. The failed connection
is closed and the error is reported as an `AnalyticsError`. After fixing the
cause, opening the same DB retries from the committed version 1. A corrupt or
non-SQLite file is rejected during read-only inspection before any backup or
DDL is attempted, and its bytes are left untouched.

Inspect pending changes without writing:

```bash
uv run skill-lifecycle migrate --database eval.db --dry-run --json
# ingest/report/compare also accept --dry-run for the migration plan
uv run skill-lifecycle ingest INPUT --database eval.db --dry-run
```

Apply explicitly with `uv run skill-lifecycle migrate --database eval.db`;
normal ingest/report/compare also auto-migrate when needed. The dry-run output
includes current version/label, target version, whether backup is required,
and the exact high-level change list.

### Concurrency and retry

Ingest uses one `BEGIN IMMEDIATE` transaction for the whole directory batch.
SQLite `busy_timeout` is 60 seconds and connections use a 60-second connect
timeout. A second process opening or ingesting the same DB waits for the
writer, then performs source-file hash and natural-key checks against the
newly committed state. It therefore skips files already committed by the first
process instead of inserting duplicates. Fact/case caches are loaded only
after the write lock is acquired.

If a process exits or a transaction fails, SQLite rolls back that batch;
previously committed batches remain. Re-running the same ingest command is
safe and idempotent. A lock timeout is returned as a CLI error rather than
corrupting the database, and the same command can be retried after the other
writer finishes. Multi-process sharding of one directory is not implemented;
processes serialize at the database write lock.

### Natural keys

The case natural key is the SHA-256 of canonical JSON for:

```text
(task_set_id, evaluator_id, model_id, config,
 asset_version or "", workflow_version or "", case_id)
```

The summary natural key is the same tuple without `case_id`. SQLite also has
an explicit `UNIQUE` constraint on those columns. `artifact_ref`, `run_id`,
`comparison_id`, and old/new model metadata are descriptive attributes, not
parts of the key.

Outcome content hashes cover:

```text
success, quality, cost_usd, latency_ms, tool_calls,
human_interventions, regression, safety_violation, trace_ref
```

First write wins. If an existing natural key arrives with the same outcome
hash, it is **skipped**. If it arrives with a different outcome hash, the
incoming row is not updated or inserted; it is stored in quarantine with
category `conflict`, reason `NATURAL_KEY_CONFLICT`, and the first fact's source
reference. Summary keys behave the same with `SUMMARY_KEY_CONFLICT`.

File mtimes are never inspected. Re-ingesting an unchanged relative path and
byte hash skips the whole file and counts its stored record count as
`skipped`. The same content under another path is processed row by row and
unchanged natural-key duplicates are skipped.

### Count conservation

For JSONL case records, one input record is one non-empty line. Every record
ends in exactly one of:

- `accepted`: a new fact was inserted.
- `quarantined`: validation or duplicate-case rules rejected it.
- `conflicts`: a valid record reused an existing natural key with different
  outcome content.
- `skipped`: unchanged content was already present (including an unchanged
  file skipped by hash).

Therefore:

```text
accepted + quarantined + conflicts + skipped = total
```

Blank lines are ignored and excluded from `total`; `source_file.line_count`
still records physical lines. Summary runs use the same four counters
separately. `--json` exposes `case_records`, `summary_runs`, `all_records`
(the sum of both), and top-level aliases for the case counters.

## 3. Data-quality reason codes

Row-level quarantine entries always include `reason_code`, `detail`,
`source_path`, and `line_number`. Group issues use the source of an anchored
summary or accepted fact and are replaced with the current set after each
ingest; row-level quarantine and conflict history is retained.

| Reason code | Meaning |
| --- | --- |
| `PARSE_ERROR` | JSONL line is not valid JSON. |
| `RECORD_NOT_OBJECT` | JSONL line or summary run is not a JSON object. |
| `MISSING_FIELD` | Required identity/result field or summary metric is absent. |
| `INVALID_TYPE` | Field has the wrong JSON type. |
| `INVALID_VALUE` | Numeric value is not finite. |
| `INVALID_CONFIG` | Unknown config, or forbidden asset/workflow version combination. |
| `INCOMPLETE_CONFIG` | A skill-bearing config lacks `asset_version`, optimized workflow lacks `workflow_version`, or a comparison is missing expected config runs. |
| `QUALITY_OUT_OF_RANGE` | `quality` is outside `[0, 1]`. |
| `SUCCESS_OUT_OF_RANGE` | Case `success` numeric value or summary `success_rate` is outside `[0, 1]`. |
| `NEGATIVE_COST` | `cost_usd < 0`. |
| `NEGATIVE_LATENCY` | `latency_ms`, p50, or p95 is negative. |
| `NEGATIVE_VALUE` | Tool calls, interventions, regressions, or safety counts are negative. |
| `LATENCY_ORDER` | Summary `latency_p50_ms > latency_p95_ms`. |
| `INCONSISTENT_TASK_SET` | Line differs from the file's majority task set. |
| `INCONSISTENT_EVALUATOR` | Line differs from the file's majority evaluator. |
| `MODEL_CONFIG_MISMATCH` | Old model appears outside `old-model+old-skill`, or a run model differs from the old/new model declared by its summary/record context. |
| `DUPLICATE_NATURAL_KEY` | Natural key repeats, including a repeat within the current batch. |
| `DUPLICATE_CASE_ID` | Same case id repeats within `(task_set, evaluator, model, config)` across version dimensions, or repeats with the natural key. |
| `NATURAL_KEY_CONFLICT` | Existing natural key has different outcome content; first version retained. |
| `SUMMARY_KEY_CONFLICT` | Existing summary natural key has different content. |
| `SUMMARY_PARSE_ERROR` | A `.json` summary file cannot be decoded or parsed. |
| `SUMMARY_INVALID` | A JSON file with a `comparison`/`runs` shape is structurally invalid. |
| `MISSING_BASELINE` | A new-model config has no accepted same-model `new-model+no-skill` cases, or a summary comparison omits that run. Lift is blank, never zero. |
| `MISSING_CASES` | A summary run has no accepted case-level group. |

All 16 keys listed in section 1 are required on ingest.
`asset_version`, `workflow_version`, and `trace_ref` may have JSON `null`
values when not applicable, but the keys themselves must be present.

Model/config checks use explicit `old_model_id`/`new_model_id` on the record,
then the matching evaluate summary (summaries are processed before all JSONL
files; artifact/config/version context is used when possible), then a unique
old-model inference for the task set/evaluator from existing facts or a
directory-wide pre-scan of old-config records. Summary runs also receive the
majority task-set/evaluator and declared old/new model checks. Ambiguous
multi-upgrade scopes are not guessed.

### Quarantine operations and CI gate

```bash
uv run skill-lifecycle quarantine list eval.db \
  --reason-code NEGATIVE_COST \
  --source-file dirty.jsonl \
  --limit 20 --json
```

`--reason-code` is exact and repeatable; `--source-file` matches a substring of
the recorded relative source path. The command prints `matching_rows` (all
matches before the sample limit), `returned_samples`, and each sample's
source file/line, category, reason, and detail. With `--json`, samples include
the stored record hash/payload metadata.

For CI:

```bash
uv run skill-lifecycle ingest INPUT --database eval.db \
  --fail-on-new-quarantine
```

If the current batch adds any quarantined or conflicting case/summary input
records, the command exits **2** after committing the audit rows and valid
facts. A repeat ingest of unchanged files adds no new quarantine records and
exits 0. Group-level issues are recomputed current state, not new per-record
events, and therefore do not trigger this flag. Without the flag, ingest keeps
its existing exit behavior.

## 4. Metric recomputation and summary tolerances

Facts are grouped exactly by:

```text
task_set_id × model_id × config
```

The row also retains the sorted set of `evaluator_id`, `asset_version`, and
`workflow_version` values. For each group, `group-metrics.csv` reports:

- `n_cases`, `successful_cases`
- mean `quality` and `success_rate`
- total and per-case `cost_usd`
- nearest-rank `latency_p50_ms` / `latency_p95_ms`
- total and per-case tool calls and human interventions
- regression count and `regression_rate = regressions / n_cases`
- safety violation count and `safety_violation_rate`
- `cost_per_success_usd = cost_total / successful_cases` (blank with zero successes)

Latency percentiles use the existing replay definition: sort the integer
latencies and select index
`ceil(q * n) - 1`, clamped to `[0, n-1]`.

Each summary run is matched to its task set/model/config group. Comparison is
performed metric by metric and written to `metric-comparison.csv`:

| Metric | Rule |
| --- | --- |
| `quality` | `abs(recomputed - summary) <= 1e-9` |
| `success_rate` | `abs(recomputed - summary) <= 1e-9` |
| `cost_usd` | `abs(recomputed - summary) <= 1e-6` |
| `latency_p50_ms`, `latency_p95_ms` | exact equality |
| `tool_calls`, `human_interventions` | exact equality |
| `regressions`, `safety_violations` | exact equality |

There is no relative tolerance. For floating-point metrics, the effective
limit is the nominal absolute tolerance plus a small binary-rounding guard:
`max(1e-15, tolerance * 1e-6)`. The guard only prevents a decimal boundary
such as `0.100001 - 0.1` from being rejected by representation error; it is
recorded in `manifest.json`, while the nominal tolerance remains in the CSV.
Exact metrics have no guard. Failed comparisons are written to
`quality-report.csv` and the Markdown reconciliation section with summary
value, recomputed value, absolute difference, tolerance, source file/line, and
`group_id`. `report --strict-quality` exits 1 when any mismatch exists; the
default still writes the report and exits 0.

## 5. Lift, cost, and cluster bootstrap

For each new-model configuration, the baseline is the **same model and task
set** with `config=new-model+no-skill`. A task-set pair contributes:

```text
quality_lift      = config quality mean - baseline quality mean
success_delta     = config success rate - baseline success rate
cost_delta        = config cost/case - baseline cost/case
```

The overall point estimate is the equal-weight mean of the paired task-set
values (one cluster per task set; multiple evaluator scopes for the same task
set are merged). `lift-by-task-set.csv` exposes every pair and group id, so the
overall point estimate can be recomputed as their arithmetic mean.

The old-model configuration has no same-model no-skill baseline in the six
configuration design; its lift fields are blank and its status is
`NOT_APPLICABLE_OLD_MODEL`. A missing baseline or a missing config in a task
set excludes that task set from the paired estimate and is listed in
`missing_baseline_task_sets` / `missing_config_task_sets`. Missing data is
never imputed as zero.

### Bootstrap method and randomness

- Resampling unit: task-set cluster.
- Each replicate draws `number_of_clusters` cluster indices with replacement.
- The same indices are used for quality, success, and cost, preserving pairing
  and cross-metric covariance.
- Default: **10,000** replicates; `--bootstrap N` / `--iterations N` configures it.
- Default seed: **42**; `--seed N` configures it.
- Each model/config uses an independent stream:
  `random.Random(f"{seed}:{lift_id}")`.
- Intervals are the 2.5% and 97.5% sample quantiles using linear interpolation
  (NumPy's default `linear` / type-7 method).
- Fewer than two paired task sets: all interval fields are blank,
  `ci_status=NOT_COMPUTABLE_FEWER_THAN_2_TASK_SETS`, and
  `ci_excludes_zero=NOT_COMPUTABLE`. One task set still has a point estimate.
- Changing the seed changes interval values and CI-derived conclusions; it
  does not change point estimates, sample counts, pair IDs, or cost/risk
  counters.

`ci_excludes_zero` is `YES_ABOVE`, `YES_BELOW`, `NO_CROSSES_ZERO`, or
`NOT_COMPUTABLE`.

### Decision policy

The report prints sample sizes per arm and per task set. The default policy:

- cost per success increase ≤ **25%** is `ACCEPTABLE`; override with
  `--cost-threshold-pct` / `--max-cost-increase-pct`;
- any candidate safety violation (> 0) blocks promotion;
- any regression-rate increase (> 0) is flagged;
- a positive quality CI entirely above zero yields:
  - `PROMOTE_CANDIDATE` only with known acceptable cost per success and no
    regression/safety risk;
  - `REVIEW_POSITIVE_LIFT_WITH_RISK` for cost or regression risk;
  - `REVIEW_POSITIVE_LIFT_COST_UNKNOWN` when either arm has zero successes;
- a CI entirely below zero yields `DO_NOT_PROMOTE_QUALITY_REGRESSION`;
- a CI crossing zero yields `INCONCLUSIVE_CI_CROSSES_ZERO`;
- fewer than two clusters yields `INCONCLUSIVE_INSUFFICIENT_TASK_SETS`.

These are explicit review policies, not changes to release state.

## 6. Cross-model comparisons

Run the dedicated command as:

```bash
uv run skill-lifecycle compare DATABASE \
  --output-dir artifacts/compare --seed 42 --bootstrap 10000
```

`compare` accepts the same database/output/bootstrap/seed options as `report`
and writes the full Markdown report plus all CSV files, including
`model-comparisons.csv` and `model-comparison-by-task-set.csv`. `report` also
writes these cross-model outputs, so existing report behavior is extended
without changing its command or defaults.

`model-comparisons.csv` compares every unordered pair of models that has
accepted data for the **same task set and config**. `model_a` sorts before
`model_b`, and every delta is **model_a - model_b**.
`model-comparison-by-task-set.csv` preserves the per-cluster values and group
IDs.

For each pair/config the report includes:

- quality means and quality delta;
- cost per successful task for each model and their delta, using pooled cost
  divided by pooled successful cases across the included task sets;
- mean task-set p95 latency and p95 delta in milliseconds;
- sample sizes (`n_a`, `n_b`) and every task-set split;
- `comparison_id`, `pair_ids`, `group_a_ids`, `group_b_ids`, and baseline group
  IDs for traceability.

The cluster bootstrap resamples whole task sets with replacement (default
10,000 replicates, same seed controls). Quality and p95 replicate statistics are
means of paired task-set differences. Cost replicates resample task-set cost
and success totals and recompute the pooled cost/success ratio; replicates
with zero successes in either arm are skipped, and
`cost_valid_bootstrap_replicates` records how many cost intervals were
defined. Percentiles use the same linear interpolation as lift.

With fewer than two common task sets, the point estimate is still emitted but
all three intervals are blank and significance is
`NOT_COMPUTABLE_FEWER_THAN_2_TASK_SETS`. Zero successes in an arm makes cost
per success and its interval `NOT_COMPUTABLE_ZERO_SUCCESSES`; no zero is
substituted.

Raw same-config model differences do not require a no-skill baseline.
Baseline-adjusted fields additionally compare each model's quality lift and
p95 change against its **same-model no-skill baseline**:

- `baseline_status=OK`: adjusted point differences are populated.
- `baseline_status=MISSING_BASELINE`: if either model lacks its no-skill group
  in a task set, all baseline-adjusted fields for that overall row are blank;
  `missing_baseline_task_sets` lists affected clusters. No zero lift or fake
  adjusted interval is emitted.
- `baseline_status=NOT_APPLICABLE_OLD_MODEL`: old-model/old-skill has no
  same-model no-skill arm in the six-config design.

`quality_significance`, `cost_significance`, and `p95_significance` state
`SIGNIFICANT_A_HIGHER`, `SIGNIFICANT_A_LOWER`,
`NOT_SIGNIFICANT_CROSSES_ZERO`, or the specific not-computable reason.
Corresponding `quality_significant`, `cost_significant`, and
`p95_significant` columns are `YES` when the CI lies entirely above/below 0,
`NO` when it crosses 0, and `NOT_COMPUTABLE` when no valid interval exists.
The Markdown conclusions explicitly state whether a significant difference
exists, the direction and basis (delta plus 95% CI), and the sample size for
each pair/config.

## 7. Task-set drill-down and sensitivity

`task-set-metrics.csv` aggregates all models at exactly
`task_set × config` and reports sample size, successful cases, quality mean,
success rate, total/per-case cost, nearest-rank p50/p95, tool calls, human
interventions, regressions, and safety violations. `model_ids`,
`evaluator_ids`, and `group_ids` preserve the underlying model-specific rows.
The Markdown report includes the same drill-down table.

`quality-regressions.csv` compares each case's quality with the same
model/task-set/evaluator/case_id no-skill baseline. Only negative deltas are
ranked; up to five worst cases are retained per model/config. The Markdown
report shows up to five across all models/configs for every task set, with
`case_id` and delta. If no matching baseline exists, that case is omitted
rather than assigned a zero change.

Leave-one-task-set-out sensitivity is computed for lift and every cross-model
pair/config:

- With at least **3** task sets, each available task set is omitted in turn and
  lift/cross-model analyses are recomputed from the remaining groups.
- The default sensitivity bootstrap count is `min(1000, --bootstrap)` and can
  be set explicitly with `--sensitivity-bootstrap`; the same seed and pairing
  rules apply.
- `sensitivity.csv` contains every omission, point estimate, CI, significance,
  decision, and whether the conclusion changed. Lift changes compare both
  decision and quality-CI class; cross-model changes compare the combined
  quality/cost/p95 significance signature.
- `sensitivity-summary.csv` counts evaluated and changed omissions and lists
  the responsible task sets. The Markdown report lists unstable targets and
  says explicitly when no conclusion changed.
- With fewer than **3** task sets, `sensitivity_status` and each summary row
  are `NOT_APPLICABLE_FEWER_THAN_3_TASK_SETS`, with no omission or pseudo-CI.

## 8. Report files and reproducibility

```bash
uv run skill-lifecycle report DATABASE \
  --output-dir artifacts/report \
  --seed 42 --bootstrap 10000
```

`report` also accepts `--database/--db/--db-path`, and `analyze` is an alias.
`compare` is the dedicated cross-model subcommand with the same options.
Outputs:

| File | Contents |
| --- | --- |
| `report.md` | decisions, zero-crossing intervals, cost/regression/safety risks, sample sizes, lift and cross-model conclusions/tables, group table, summary mismatches, DQ summary |
| `group-metrics.csv` | one row per task set/model/config plus `group_id`, `triple_id`, `fact_ids`, `fact_refs` |
| `task-set-metrics.csv` | all-model `task_set × config` quality, success, cost, p50/p95, counts, and sample size |
| `quality-regressions.csv` | top-five per-model/config quality declines versus same-case no-skill, with case IDs, deltas, and source refs |
| `sensitivity.csv` | per-omission lift/cross-model recomputation and change flag |
| `sensitivity-summary.csv` | stable/unstable conclusion summary and changed task sets; explicit N/A below 3 clusters |
| `lift.csv` | overall point estimates, CIs, cost per success, regression/safety rates, decisions, pair/group IDs, missing task sets |
| `lift-by-task-set.csv` | one `pair_id` per task set with both arms and group IDs |
| `model-comparisons.csv` | overall pairwise quality/cost/p95 differences, CIs, significance, sample sizes, baseline status, and trace IDs |
| `model-comparison-by-task-set.csv` | one `mpair` per task set/model pair with raw and baseline-adjusted values |
| `metric-comparison.csv` | every summary metric comparison, including matches |
| `quality-report.csv` | every quarantine reason row plus failed summary comparisons |
| `quarantine.csv` | one row per isolated source record, with primary `reason_code`, `reason_codes` for all codes, detail, source file/line, hash, raw record |
| `group-issues.csv` | one row per current missing-baseline/incomplete-comparison group issue |
| `case-facts.csv` | every accepted fact and its source/payload hashes |
| `manifest.json` | input SHA-256 hashes, physical/record/summary counts, seed, bootstrap method, tolerances, row counts, batch IDs/times, report-file SHA-256 hashes |

`report.md` and all CSV files contain no wall-clock timestamp or batch id and
are byte-identical for the same database contents and seed. Fresh databases
built from the same input files also produce identical report/CSV bytes when
ingestion order is the same. `manifest.json` is deterministic except for
`generated_at` and `batches` (IDs and first-ingest timestamps);
`--generated-at` can fix the former for testing.

## 9. Synthetic and scale demos

```bash
uv run python scripts/generate_synthetic_eval.py \
  --output artifacts/demo/input \
  --seed 20261214 \
  --cases 20 \
  --demo-anomalies
```

The generator uses three models in three cyclic valid old/new pairs, six
configurations per comparison, two task sets, and 20 cases per config/task
set: `3 × 6 × 2 × 20 = 720` clean case records and 36 valid summary runs. Each
model is new in one pair and old in another, so every comparison satisfies the
old/new model rule. `--demo-anomalies` adds malformed/invalid/inconsistent,
duplicate, conflict, incomplete, latency-order, missing-config, and
tampered-summary examples.

See `artifacts/demo/README.md` for the preserved database, report, command
output, and observed counts from this checkout.

### Scale validation and measured timings

```bash
uv run python scripts/run_scale_demo.py \
  --output artifacts/scale --task-sets 60 --cases 20 --bootstrap 10000
```

The scale input contains `60 task sets × 3 comparisons × 6 configs × 20 cases
= 21,600` clean case records and `60 × 3 × 6 = 1,080` generated summary runs
(180 evaluate summary files with six runs each). The anomaly injector adds 13
JSONL lines and one six-run latency-anomaly summary copy, so the first ingest
sees 21,613 case lines and 1,085 summary runs.

Measured in this environment with Python 3.11.14 and a local filesystem:

| Stage | Seconds |
| --- | ---: |
| Synthetic generation | 0.253 |
| First single-process ingest | **1.509** |
| Repeat ingest (all files unchanged) | 0.534 |
| Report with 10,000 bootstrap replicates plus leave-one-out sensitivity | 21.209 |
| Total | 23.506 |

First-ingest case counters: accepted **21,600**, quarantined **11**, conflicts
**2**, skipped **0**; `21,600 + 11 + 2 = 21,613`. Summary counters: accepted
**1,079**, quarantined **1**, skipped **5**, conflicts **0**. The repeat ingest
accepted **0** case facts and **0** summary runs; it skipped 21,613 case lines
and 1,085 summary runs. `case_fact` remained **21,600** rows and `summary_run`
remained **1,079** rows. The report contains **1,080** task-set/model/config
groups and **18** overall model-pair/config comparisons.

The report stage includes 60 leave-one-task-set-out recomputations at 1,000
sensitivity bootstrap replicates each; the full-sample analysis itself uses
10,000 replicates. These numbers are an observed local result, not a benchmark
guarantee for other disks or CPUs. `artifacts/scale/timing.json` preserves the
exact stage timings and count deltas. The regression test
`test_twenty_thousand_case_scale_ingests_within_limit_and_is_idempotent`
builds the same 21,600/1,080-run dataset, enforces the 60-second first-ingest
limit, and checks repeat-ingest row-count stability.

## 10. Verification

```bash
uv sync --locked
uv run pytest
uv run ruff check .
uv run mypy src tests
```
