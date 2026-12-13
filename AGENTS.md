# Repository Guidelines

## Project Overview

The Model-Aware Skill Lifecycle Platform manages versioned Agent Skills and Workflows and re-evaluates them as models change. Build the asset management and lifecycle logic; reuse existing optimizers, evaluators, and agent harnesses. Prioritize Skill import, CRUD, Git versioning and rollback, then safe merge/split and dependency tracking.

**Status (verified):** Python 3.11+ (`uv` + `hatchling`) package scaffold initialized (`pyproject.toml`, `uv.lock`, `src/skill_lifecycle/`, `tests/test_smoke.py`). Platform domain logic, registries, resolver, and CI config remain unbuilt. Harness metadata (`.dsh-pi/`) is local and ignored. Never describe an unbuilt behavior, command, or test as existing.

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

- `skills/<skill-name>/adapters/` holds model-specific overlays.
- `skills/<skill-name>/references/` and `scripts/` hold skill-bundled material and executables, not platform tooling.
- `skills/<skill-name>/evaluations/` holds skill evaluation inputs. No application source layout has been selected.

Create these only when a task needs them; do not pre-build the tree.

## Development Commands

- Install / sync environment: `uv sync`
- Run tests: `uv run pytest`
- Lint: `uv run ruff check .`
- Type-check: `uv run mypy src tests`

Format-only check for a future skill, requiring a separately installed CLI: `skills-ref validate ./skills/medical-literature`. It is not installed in this environment and is not a behavioral test.

## Code Conventions & Common Patterns

- Follow the [Agent Skills specification](https://agentskills.io/specification). Use lowercase hyphenated skill names matching their directory names. Keep shared domain rules in `SKILL.md`, model-specific guidance in adapters, and orchestration out of both.
- Keep provider and storage dependencies behind injectable interfaces so registry, resolver, and release logic can be tested independently.
- Keep a candidate separate from the published revision: a failed replay or approval must leave the published revision unchanged.
- Distinguish **deduplicate**, **consolidate**, and **compose** (keeps the component skills). Never merge by concatenating Markdown. Preserve provenance, dependencies, applicability, original task sets, and a rollback path.
- No formatter, naming style, async model, or error-handling convention is established. Prefer boring choices; add tooling config only when it is exercised.
- Adding a language, runtime, or package manager is an architectural decision. State it explicitly instead of defaulting silently.

## Known Pitfalls

- **Empty repo:** any command you assume (`npm test`, `make`, `pytest`) fails. Confirm before running.
- **Nothing to version yet:** the repo exists but history holds documentation only, so skill versioning, rollback, and diff-based asset review remain unbuilt until assets land.
- **Preview dependencies:** when integrating SkillOpt-Sleep, pin and verify a source revision; the published package may lack documented capabilities.
- **Do not reimplement harnesses or optimizers.** If a capability seems missing, record the gap instead of building a substitute runtime.
- **Skill format ≠ skill quality.** Passing `skills-ref` proves syntax; only replay against real task sets proves behavior.

## Testing & QA

`pytest`, `ruff`, and `mypy` are configured in `pyproject.toml` (with an initial smoke test in `tests/test_smoke.py`); no CI gate or coverage target exists yet. All automated asset changes must pass replay and regression checks before publication. For merges, replay the source skills’ original task sets and require human review or an explicit approval policy.

For model upgrades, compare **old model + old Skill** against five new-model configurations: **no Skill**, **old Skill**, **Core only**, **Core + Adapter**, and **optimized Workflow**. Measure skill lift against the same model’s no-skill baseline. Record asset and model versions, task set, evaluator, and outcomes; compare quality, success, cost, latency, tool calls, human intervention, regressions, and safety. Validate candidates independently and stage passing releases before broad rollout.
