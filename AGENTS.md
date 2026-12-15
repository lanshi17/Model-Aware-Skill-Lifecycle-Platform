# Repository Guidelines

## Project Overview

The Model-Aware Skill Lifecycle Platform manages versioned Agent Skills and Workflows and re-evaluates them as models change. Build the asset management and lifecycle logic; reuse existing optimizers, evaluators, and agent harnesses. Prioritize Skill import, CRUD, Git versioning and rollback, then safe merge/split and dependency tracking.

**Status (verified):** Python 3.11+ (`uv` + `hatchling`) package with tested `src/skill_lifecycle/domain/` and `src/skill_lifecycle/spec/` layers. Domain: value types, model profiles, skill core plus adapters, the core/adapter resolver, candidate-to-release promotion, the six-configuration upgrade comparison, merge/split plans, and workflow DAG validation. Spec: `SKILL.md` frontmatter constraints, directory/name checks, adapter layout, and conversion to a domain skill. Storage: a Git content store with version tags, plus in-memory and SQLite metadata registries behind the `ports.py` protocols. Service and CLI: validated import (pending or approved), candidate decisions, audited rollback, and deduplicate/consolidate/compose/split orchestration with provenance and non-destructive retirement, exposed as `skill-lifecycle validate|import|list|show|approve|rollback|merge|split`. Execution: a harness protocol with a subprocess adapter, task-set loading, replay aggregation, and the six-configuration upgrade runner exposed as `skill-lifecycle evaluate`. Analytics: `evaluate --records-dir` emits per-case JSONL, `ingest` stores immutable facts with source hashes/batches and quarantines dirty or conflicting rows, and `report`/`compare` recompute metrics, check summaries, and write same-model lift plus cross-model quality/cost/p95 cluster-bootstrap Markdown/CSV analysis. Reports include task-set drill-downs, per-case quality declines, and leave-one-out sensitivity; `quarantine list` and `--fail-on-new-quarantine` support CI operations. The analysis SQLite schema is versioned (currently v2) with automatic pre-migration backups, dry-run inspection, transactional v1→v2 migration, and serialized concurrent ingestion. Optimizer integration (SkillOpt/GEPA) and trace payload persistence remain unbuilt; CI runs the pytest/ruff/mypy gates. Harness metadata (`.dsh-pi/`) is local and ignored. Never describe an unbuilt behavior, command, or test as existing.

## Architecture & Data Flow

- **Management Plane:** Owns Skill, Workflow, and Model registries, model capability profiles, and the resolver that combines a shared Skill Core with the applicable model Adapter. Workflows remain independently versioned assets.
- **Execution Plane:** Existing harnesses such as Codex, Claude Code, or OpenCode execute resolved assets with tools and produce traces and feedback. Do not build a new runtime.
- **Evolution Plane:** Integrates SkillOpt-Sleep for historical replay, SkillOpt for skill optimization, and GEPA for workflow and prompt optimization. Optimizers propose changes; they do not publish them.
- **State ownership:** Git holds skill content and revisions; PostgreSQL holds asset metadata and relationships; object storage holds traces and evaluation artifacts.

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

Create these only when a task needs them; do not pre-build the tree.

Application source uses a `src/` layout. `src/skill_lifecycle/domain/` holds framework-free models and rules; `src/skill_lifecycle/spec/` parses and validates skill bundles; `src/skill_lifecycle/ports.py` declares the injectable content/metadata interfaces; `src/skill_lifecycle/storage/` implements them (Git content store, in-memory and SQLite registries); `src/skill_lifecycle/service.py` coordinates import/decide/rollback, `src/skill_lifecycle/merge.py` validates and executes merge/split plans, `src/skill_lifecycle/execution/` wraps external harnesses and runs replays, `src/skill_lifecycle/analytics/` ingests/validates/recomputes/reports evaluation records, and `src/skill_lifecycle/cli.py` is the argparse entry point.

Git revisions are committed under `<kind>/<name>/` and tagged `<kind>/<name>/v<version>`; registry records reference them through `ContentRef`.

Merges never generate or concatenate content: consolidate/compose require an authored, validated bundle plus an approval decision. Task-set coverage is enforced from each source's `evaluations/` directories, deduplicate requires identical released content, and sources are retired (never deleted) with `superseded_by` so content and tags remain for rollback.

Harness contract: `SubprocessHarness` sends one `HarnessRequest` JSON object on stdin and expects one `HarnessOutcome` JSON object on stdout with exit code 0. A harness error aborts the replay, so a comparison is never silently incomplete; only trace references are captured, not trace payloads.

## Development Commands

- Install / sync environment: `uv sync`
- Run tests: `uv run pytest`
- Lint: `uv run ruff check .`
- Type-check: `uv run mypy src tests`
- CI equivalent (Python 3.11): `.github/workflows/ci.yml` runs `uv sync --locked`, then ruff, mypy, and pytest.
- CLI: `uv run skill-lifecycle --help`; runtime state defaults to `.skill-lifecycle/` (ignored).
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

- **CI is the authoritative gate:** `.github/workflows/ci.yml` runs `uv sync --locked`, ruff, mypy, and pytest on Python 3.11; a green local run on a newer interpreter does not prove the floor version.
- **No skill assets yet:** Git holds the platform source, not versioned skills, so import, rollback, and diff-based asset review remain unbuilt until assets land.
- **Preview dependencies:** when integrating SkillOpt-Sleep, pin and verify a source revision; the published package may lack documented capabilities.
- **Do not reimplement harnesses or optimizers.** If a capability seems missing, record the gap instead of building a substitute runtime.
- **Skill format ≠ skill quality.** Passing `skills-ref` proves syntax; only replay against real task sets proves behavior.

## Testing & QA

`pytest`, `ruff`, and `mypy` are configured in `pyproject.toml` and run by CI (`.github/workflows/ci.yml`) on Python 3.11; there is no coverage target yet. All automated asset changes must pass replay and regression checks before publication. For merges, replay the source skills’ original task sets and require human review or an explicit approval policy.

For model upgrades, compare **old model + old Skill** against five new-model configurations: **no Skill**, **old Skill**, **Core only**, **Core + Adapter**, and **optimized Workflow**. Measure skill lift against the same model’s no-skill baseline. Record asset and model versions, task set, evaluator, and outcomes; compare quality, success, cost, latency, tool calls, human intervention, regressions, and safety. Validate candidates independently and stage passing releases before broad rollout.
