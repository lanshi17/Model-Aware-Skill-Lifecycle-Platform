# Synthetic evaluation demo

Generated from the repository root with the fixed seed `20261214` and report
bootstrap seed `42` / 10,000 replicates. **All outcomes are synthetic and are
not evidence about real models or skills.**

## Commands and captured output

```bash
uv run python scripts/generate_synthetic_eval.py \
  --output artifacts/demo/input \
  --seed 20261214 --cases 20 --demo-anomalies \
  | tee artifacts/demo/generate.out.txt

uv run skill-lifecycle ingest artifacts/demo/input \
  --database artifacts/demo/analysis.db \
  --batch-id demo-ingest-001 --json \
  | tee artifacts/demo/ingest.out.json

# Re-ingest unchanged files to demonstrate content-hash idempotency.
uv run skill-lifecycle ingest artifacts/demo/input \
  --database artifacts/demo/analysis.db \
  --batch-id demo-ingest-002 --json \
  | tee artifacts/demo/ingest-second.out.json

uv run skill-lifecycle report artifacts/demo/analysis.db \
  --output-dir artifacts/demo/report \
  --seed 42 --bootstrap 10000 \
  | tee artifacts/demo/report.out.txt
```

`reproducibility.out.txt` records a second report run: `report.md` and all
ten CSV files were byte-identical, and the manifest matched after excluding
`generated_at` and `batches`.

## Observed counts

Clean generation contains `3 models × 6 configs × 2 task sets × 20 cases =
720` case records and `3 × 2 × 6 = 36` summary runs. The anomaly injector adds
13 JSONL lines and one extra latency-invalid summary file. It also removes
`new-model+core-only` from the second existing summary and tampers one
existing quality value.

First ingest:

- Case records: total **733**, accepted **720**, quarantined **11**,
  conflicts **2**, skipped **0**. `720 + 11 + 2 + 0 = 733`.
- Summary runs: total **41**, accepted **35**, quarantined **1**,
  conflicts **0**, skipped **5**. The five skipped runs are unchanged copies
  in the latency-anomaly summary; the altered p50/p95 run is quarantined with
  `LATENCY_ORDER`.
- Combined input units: total **774**, accepted **755**, quarantined **12**,
  conflicts **2**, skipped **5**; conservation holds.
- Current group issues: **1** (`INCOMPLETE_CONFIG`, missing
  `new-model+core-only` in one summary comparison).

Second ingest of the same unchanged directory:

- Case records: accepted **0**, quarantined **0**, conflicts **0**, skipped
  **733**.
- Summary runs: accepted **0**, quarantined **0**, conflicts **0**, skipped
  **41**.
- All **44** files skipped by `(relative_path, content_hash)`.

Report:

- **36** recomputed task-set/model/config groups, each with 20 cases.
- **18** overall lift rows (five new-model configs plus old-model/old-skill for
  each of three models), with `n=40/40` for paired new-model arms across two
  task sets.
- **18** overall cross-model pair/config comparisons (three unordered model
  pairs × six configs), each with quality, cost/success, and p95 differences,
  bootstrap intervals, significance, sample sizes, and baseline status.
- **315** summary metric cells compared (35 stored summary runs × 9 metrics);
  **1 mismatch**: the deliberately tampered
  `model-beta/new-model+core-adapter` quality `0.99` versus recomputed
  `0.764594250000` in `summaries/upgrade-alpha-to-beta-medical-qa-v3.json`.
- **17** SQLite quarantine reason rows (multiple reason codes can share one
  input line). `quarantine.csv` collapses them to **14** isolated
  source-record rows; `group-issues.csv` contains **1** current incomplete
  comparison. Every row includes source file and line.

## Report findings on this synthetic data

- All 12 non-baseline new-model skill/workflow configurations have quality
  bootstrap intervals entirely above zero.
- Under the demo policy (cost per successful task increase ≤ 25%, no new
  safety violations), all 12 have acceptable cost per success; the largest
  increase is approximately **21.18%** for
  `model-alpha/new-model+optimized-workflow`.
- `model-beta/new-model+core-adapter` and
  `model-beta/new-model+optimized-workflow` are marked
  `DO_NOT_PROMOTE_SAFETY_RISK` because each has one accepted safety violation
  despite positive quality lift.
- The old-model/old-skill rows have blank lift and baseline fields because
  the six-configuration design has no same-model old-model no-skill baseline.
- The incomplete summary is listed explicitly; no missing configuration is
  fabricated as a zero-lift row.

## Generated files

The demo output is reproducible with the commands above and lives under the ignored `artifacts/demo/` directory when you run them. A run produces:

- `analysis.db`: batches, source-file hashes, facts, summaries, and quarantine.
- `input/`: generated JSONL and evaluate-shaped summary JSON.
- `report/report.md`: main narrative and tables.
- `report/group-metrics.csv`: group metrics plus `fact_ids`/`fact_refs`.
- `report/lift.csv` and `report/lift-by-task-set.csv`: overall and paired
  cluster-level lift/differences.
- `report/model-comparisons.csv` and
  `report/model-comparison-by-task-set.csv`: cross-model quality, cost, and
  p95 comparisons with confidence intervals and baseline-adjusted fields.
- `report/quality-report.csv`: all DQ reason rows and summary mismatches.
- `report/quarantine.csv`: one row per isolated raw record, all reason codes,
  source files, and lines.
- `report/group-issues.csv`: missing-baseline and incomplete-comparison issues.
- `report/case-facts.csv`: accepted fact-level audit trail.
- `report/metric-comparison.csv`: all nine metrics per summary run.
- `report/manifest.json`: input hashes, counts, seed, bootstrap settings,
  tolerances, batches, and report-file hashes.
