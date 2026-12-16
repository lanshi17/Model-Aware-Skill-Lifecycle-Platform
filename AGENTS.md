# Repository Guidelines

## Project Overview

The Model-Aware Skill Lifecycle Platform manages versioned Agent Skills and Workflows and re-evaluates them as models change. Build the asset management and lifecycle logic; reuse existing optimizers, evaluators, and agent harnesses. Prioritize Skill import, CRUD, Git versioning and rollback, then safe merge/split and dependency tracking.

**Status (verified):** Python 3.11+ (`uv` + `hatchling`) package with tested `src/skill_lifecycle/domain/` and `src/skill_lifecycle/spec/` layers. Domain: value types, model profiles, skill core plus adapters, the core/adapter resolver, candidate-to-release promotion, the six-configuration upgrade comparison, merge/split plans, and workflow DAG validation. Spec: `SKILL.md` frontmatter constraints, directory/name checks, adapter layout, skill conversion, and workflow JSON bundle parsing. Storage: a Git content store with version tags, in-memory and SQLite metadata registries behind the `ports.py` protocols, and a `TraceStore` protocol with a directory backend for optional trace payload JSON. Service and CLI: validated skill and workflow import (pending or approved), candidate decisions, audited rollback, and deduplicate/consolidate/compose/split orchestration with provenance and non-destructive retirement, exposed as `skill-lifecycle validate|import|list|show|approve|rollback|merge|split|diff` plus `skill-lifecycle workflow import|list|show|approve|rollback` and `skill-lifecycle model import|list|show|delete`. Optimization: an external-optimizer protocol and subprocess adapter accept complete skill or workflow replacement bundles and stage them as pending `origin=optimizer` candidates without publishing, exposed as `skill-lifecycle optimize`; vendor SkillOpt/GEPA/SkillOpt-Sleep packages and wrappers are not bundled. Execution: a harness protocol with a subprocess adapter, task-set loading, replay aggregation, optional trace payload persistence, and the six-configuration upgrade runner exposed as `skill-lifecycle evaluate`. Analytics: `evaluate --records-dir` emits per-case JSONL, `ingest` stores immutable facts with source hashes/batches and quarantines dirty or conflicting rows, and `report`/`compare` recompute metrics, check summaries, and write same-model lift plus cross-model quality/cost/p95 cluster-bootstrap Markdown/CSV analysis. Reports include task-set drill-downs, per-case quality declines, and leave-one-out sensitivity; `quarantine list` and `--fail-on-new-quarantine` support CI operations. The analysis SQLite schema is versioned (currently v2) with automatic pre-migration backups, dry-run inspection, transactional v1→v2 migration, and serialized concurrent ingestion. Committed sample assets live at `skills/medical-literature/` (core, Claude/GPT adapters, references, citation checker, `medical-qa-v3`/`medical-qa-v4` evaluation task sets), `skills/clinical-trial-extraction/` (core, Claude adapter, references, `trial-extraction-v1` evaluation task set), and `workflows/clinical-evidence-review/workflow.json`; `tests/test_sample_assets.py` runs them through validate, model/workflow imports, skill import/approve/optimize/rollback/diff, six-configuration evaluate, trace records, ingest/report with a deterministic test harness, consolidate, and split. Installed-skill management defaults to `~/.agents/skills/` (override with `--skills-root` or `SKILL_LIFECYCLE_SKILLS_ROOT`): `sync` scans that root, appends add/change/remove/invalid events to the local JSONL ledger (`.skill-lifecycle.jsonl`, override `SKILL_LIFECYCLE_EVENTS`), and with `--apply` stages valid changes as pending candidates; `events list|summary|report` query the ledger; `events install-hook` installs the post-tool `skill.read` hook modeled on skill-usage. Multi-device sharing configures `SKILL_LIFECYCLE_SHARED_LEDGER` (or `--shared-ledger`) to a synced directory of per-device `<device>.jsonl` shards; when unset, `<skills-root>/.skill-lifecycle-shared/` is auto-detected so a shared ledger directory committed in the skill library activates after pull. The hook and CLI mirror writes there, `events share` backfills the local device shard, and readers merge local plus shared shards with deduplication (`usage report --local-only` excludes shared shards). `library install-bootstrap --sync-repo` installs a managed skills-repo post-merge hook that runs the library bootstrap silently, and the library launcher refreshes an existing platform checkout with `git pull --ff-only`, so later library pulls refresh platform, CLI, hook, and shared ledger behavior. `search` ports skill-router's BM25 ranking (name 3x, CJK mapping, visible/hidden filters) and records `skill.search` events with query/hits/ranks. `usage report` merges platform read/search events with the legacy `.skill-usage.jsonl`, device shards, remote cache, and optional transcript backfill; per-skill signals include `calls`, `search_assisted_reads`, `search_bias` (reads preceded by a search hit within the window), `search_hits`, `search_top_hits`, and `search_priority`, and skill optimizer requests receive the target skill's usage signals unless `--no-usage` is set. Installed sync uses frontmatter compatibility mode for pack extensions (`hide`, `dependencies`, nested metadata); strict `validate`/`import` reject them unless `--allow-extensions` is passed. CI runs the pytest/ruff/mypy gates. Harness metadata (`.dsh-pi/`) is local and ignored. Never describe an unbuilt behavior, command, or test as existing.

Unified installed-skill management: `skill-lifecycle agents status|sync` reconciles symlinks in Claude/Codex/OpenCode skill roots against active released registry skills (release-gated; only symlinks are managed, real directories are preserved). `skill-lifecycle retire NAME --reviewer REVIEWER` retires a skill without deleting release history, `skill-lifecycle usage migrate` folds legacy skill-usage ledger/shards into lifecycle `skill.read` events, and `sync` tracks removals after cleanup. Real-library state lives outside the repo under `~/.agents/skills/` and the ignored `.skill-lifecycle/` runtime directory.

## Architecture & Data Flow

- **Management Plane:** Owns Skill, Workflow, and Model registries, model capability profiles, and the resolver that combines a shared Skill Core with the applicable model Adapter. Workflows remain independently versioned assets.
- **Execution Plane:** Existing harnesses such as Codex, Claude Code, or OpenCode execute resolved assets with tools and produce traces and feedback. Do not build a new runtime.
- **Evolution Plane:** Integrates external optimizers such as SkillOpt-Sleep for historical replay, SkillOpt for skill optimization, and GEPA for workflow and prompt optimization through the optimizer protocol/subprocess adapter. Optimizers propose changes as pending candidates; they do not publish them.
- **State ownership:** Git holds skill and workflow content and revisions; PostgreSQL holds asset metadata and relationships; object storage holds traces and evaluation artifacts (`TraceStore`, with a local directory adapter available now).

```mermaid
flowchart LR
  A[Registry and resolver] --> B[Agent harness]
  B -->|Traces and feedback| C[Replay and candidate generation]
  C --> D[Independent validation and approval]
  D -->|Pass| E[Versioned release]
  D -->|Fail| F[Record rejection]
```

## Key Directories

Proposed layout, using `skills/medical-literature/` as an example:

- `skills/<skill-name>/adapters/` holds model-specific overlays, one directory per adapter key; each `adapters/<adapter-key>/SKILL.md` uses the same frontmatter format as the skill.
- `skills/<skill-name>/references/`, `scripts/`, and `assets/` hold skill-bundled documentation, executables, and static resources, not platform tooling.
- `skills/<skill-name>/evaluations/` holds skill evaluation inputs.

Create these only when a task needs them; do not pre-build the tree. The committed samples above exercise this layout plus `evaluations/<task-set-id>/cases.json` and `evaluator.json`.

Application source uses a `src/` layout. `src/skill_lifecycle/domain/` holds framework-free models and rules; `src/skill_lifecycle/spec/` parses and validates skill bundles and workflow bundles; `src/skill_lifecycle/ports.py` declares the injectable content/metadata/trace interfaces; `src/skill_lifecycle/storage/` implements them (Git content store, in-memory and SQLite registries, directory trace store); `src/skill_lifecycle/service.py` and `src/skill_lifecycle/workflow_service.py` coordinate asset import/decide/rollback, `src/skill_lifecycle/merge.py` validates and executes merge/split plans, `src/skill_lifecycle/review.py` renders read-only diffs between asset versions, `src/skill_lifecycle/execution/` wraps external harnesses and runs replays, `src/skill_lifecycle/optimization/` wraps external optimizers and stages proposals, `src/skill_lifecycle/analytics/` ingests/validates/recomputes/reports evaluation records, and `src/skill_lifecycle/cli.py` is the argparse entry point.

Git revisions are committed under `<kind>/<name>/` and tagged `<kind>/<name>/v<version>`; registry records reference them through `ContentRef`.

Merges never generate or concatenate content: consolidate/compose require an authored, validated bundle plus an approval decision. Task-set coverage is enforced from each source's `evaluations/` directories, deduplicate requires identical released content, and sources are retired (never deleted) with `superseded_by` so content and tags remain for rollback.

Harness contract: `SubprocessHarness` sends one `HarnessRequest` JSON object on stdin and expects one `HarnessOutcome` JSON object on stdout with exit code 0. A harness error aborts the replay, so a comparison is never silently incomplete. Each outcome may include a JSON `trace_payload` alongside `trace_ref`; replay persists payloads only when a `TraceStore` is configured (for example `evaluate --trace-dir DIR`), while case records and comparison outputs continue to capture trace references.

Optimizer contract: `SubprocessOptimizer` sends one `OptimizerRequest` JSON object on stdin (released base files plus optional target model, task set, usage signals, feedback, and metadata) and expects one `OptimizationProposal` JSON object on stdout with exit code 0. Proposals are validated and committed as pending candidates with `origin=optimizer`; they are never promoted by the optimizer command. Vendor optimizer wrappers are supplied externally.

## Development Commands

- Install / sync environment: `uv sync`
- Run tests: `uv run pytest`
- Lint: `uv run ruff check .`
- Type-check: `uv run mypy src tests`
- CI equivalent (Python 3.11): `.github/workflows/ci.yml` runs `uv sync --locked`, then ruff, mypy, and pytest with branch coverage.
- Coverage: `uv run coverage run --branch -m pytest -q && uv run coverage report` (configured in `pyproject.toml` with `fail_under = 95`).
- CLI: `uv run skill-lifecycle --help`; runtime state defaults to `.skill-lifecycle/` (ignored).
- Sample validation: `uv run skill-lifecycle validate skills/medical-literature` and `uv run skill-lifecycle validate skills/clinical-trial-extraction`; full sample lifecycle test: `uv run pytest -q tests/test_sample_assets.py`.
- Installed skills/events: `uv run skill-lifecycle sync --dry-run --json` (default `~/.agents/skills/`), `uv run skill-lifecycle sync --apply`, `uv run skill-lifecycle list --json`, `uv run skill-lifecycle events summary --json`, `uv run skill-lifecycle events list --skill NAME --json`, `uv run skill-lifecycle events install-hook`, `uv run skill-lifecycle events sync --json`, `uv run skill-lifecycle events install-timer --json`.
- Unified library operations guide: `docs/unified-skill-library.md`; docs index: `docs/README.md`; synthetic demo notes: `docs/synthetic-demo.md` and `docs/scale-timing.json`.
- Multi-agent/unified library: `uv run skill-lifecycle agents status --json`, `uv run skill-lifecycle agents sync [--dry-run] --json` (roots: Claude, Codex, OpenCode; override with `SKILL_LIFECYCLE_AGENT_ROOTS` JSON), `uv run skill-lifecycle approve NAME VERSION --reviewer REVIEWER`, `uv run skill-lifecycle retire NAME --reviewer REVIEWER`, `uv run skill-lifecycle usage migrate [--dry-run] --json`.
- Discovery/audit: `uv run skill-lifecycle discover --json` reports managed/linked/unmanaged/broken skills across the central library and agent roots; `uv run skill-lifecycle audit [--strict] --json` checks bundle validity, release content hashes, missing sources, agent links, hook freshness, event-ledger parseability, and legacy artifacts.
- Visualization: `uv run skill-lifecycle visualize [--output .skill-lifecycle/dashboard.html] [--json]` (alias `dashboard`) writes a self-contained HTML dashboard with a composite SVG panel covering top skills, 14-day read activity, usage/search signals, agent roots, management state, discovery, and audit status.
- Routing/usage: `uv run skill-lifecycle search QUERY --top 5 [--visible|--hidden] [--usage-aware] [--usage-weight 0.25] --json`, `uv run skill-lifecycle usage report --skills-root ~/.agents/skills --missing --sort calls|usage_score|search_bias|search_priority|name --json` (aliases `usage summary`; `--local-only`, `--backfill`, `--since`).
- Evaluation: `uv run skill-lifecycle evaluate --help`; task sets are directories with `cases.json`/`cases.jsonl` and `evaluator.json`.
- Evaluation analytics: `uv run skill-lifecycle ingest --help`, `uv run skill-lifecycle report --help`; see `docs/evaluation-analytics.md` for natural keys, DQ codes, tolerances, bootstrap, and reproducibility.

Format-only check for a future skill, requiring a separately installed CLI: `skills-ref validate ./skills/medical-literature`. It is not installed in this environment and is not a behavioral test.

## Code Conventions & Common Patterns

- Follow the [Agent Skills specification](https://agentskills.io/specification). Use lowercase hyphenated skill names matching their directory names. Keep shared domain rules in `SKILL.md`, model-specific guidance in adapters, and orchestration out of both.
- Keep provider and storage dependencies behind injectable interfaces so registry, resolver, and release logic can be tested independently.
- Keep a candidate separate from the published revision: a failed replay or approval must leave the published revision unchanged.
- Distinguish **deduplicate**, **consolidate**, and **compose** (keeps the component skills). Never merge by concatenating Markdown. Preserve provenance, dependencies, applicability, original task sets, and a rollback path.
- No formatter, naming style, async model, or error-handling convention is established. Prefer boring choices; add tooling config only when it is exercised.
- Adding a language, runtime, or package manager is an architectural decision. State it explicitly instead of defaulting silently.

## Known Pitfalls

- **CI is the authoritative gate:** `.github/workflows/ci.yml` runs `uv sync --locked`, ruff, mypy, and pytest with branch coverage (`fail_under = 95`) on Python 3.11; a green local run on a newer interpreter does not prove the floor version.
- **Sample assets use a deterministic test harness:** the committed skills and workflow exercise the full CLI lifecycle, but `tests/test_sample_assets.py` scores them with a deterministic subprocess harness, not a real Codex/Claude Code/OpenCode model run; real-provider replay still requires configuring a harness command and task set.
- **Default installed-root writes are local-first:** lifecycle CLI mutations append to `~/.agents/skills/.skill-lifecycle.jsonl` unless `SKILL_LIFECYCLE_EVENTS` redirects or disables it; tests isolate this via `tests/conftest.py`. The read hook only records `read skill://<name>` and never blocks tool calls.
 - **Agent link reconciliation is release-gated and non-destructive:** `agents sync` only links active registry skills with a released revision whose central source directory exists; it prunes/replaces symlinks under the central root but never removes real directories or links outside the central root. Conflicts are reported and exit nonzero.
- **Discovery and audit are read-only:** `discover` reports unmanaged/external skill directories without adopting them; `audit` exits nonzero on errors, and with `--strict` also on warnings. Hidden/system agent slots are ignored by discovery.
- **Usage signals are review variables, not an automatic release gate:** `calls`, `search_bias` (search-assisted share within the search window), `search_priority`, and the derived `usage_score` (`log1p(calls) + 0.5 * log1p(search_priority)`) are local/merged telemetry lower bounds; they feed `usage report`, optional `search --usage-aware` ranking, and optimizer feedback, while release promotion still requires replay and explicit approval.
- **Preview dependencies:** when wiring a SkillOpt-Sleep wrapper, pin and verify a source revision; the published package may lack documented capabilities.
- **Do not reimplement harnesses or optimizers.** The subprocess adapters only exchange JSON with existing runtimes and optimizer wrappers; if a capability seems missing, record the gap instead of building a substitute runtime.
- **Skill format ≠ skill quality.** Passing `skills-ref` proves syntax; only replay against real task sets proves behavior.

## Testing & QA

`pytest`, `ruff`, `mypy`, and branch coverage are configured in `pyproject.toml` and run by CI (`.github/workflows/ci.yml`) on Python 3.11; coverage has a 95% fail-under gate. All automated asset changes must pass replay and regression checks before publication. For merges, replay the source skills’ original task sets and require human review or an explicit approval policy.

For model upgrades, compare **old model + old Skill** against five new-model configurations: **no Skill**, **old Skill**, **Core only**, **Core + Adapter**, and **optimized Workflow**. Measure skill lift against the same model’s no-skill baseline. Record asset and model versions, task set, evaluator, and outcomes; compare quality, success, cost, latency, tool calls, human intervention, regressions, and safety. Validate candidates independently and stage passing releases before broad rollout.
