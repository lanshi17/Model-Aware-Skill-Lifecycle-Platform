---
name: medical-literature
description: Search, appraise, and synthesize clinical literature with explicit evidence grading, citation traceability, and uncertainty reporting.
license: MIT
compatibility: Requires file reading and a Python 3 runtime for the bundled citation checker.
metadata:
  domain: healthcare
  task: evidence-synthesis
  version: "1.0"
allowed-tools: Read Grep Glob Bash
---

# Medical Literature Review

Use this skill to answer clinical questions from published literature without
inventing citations, hiding uncertainty, or presenting association as causation.

## Workflow

1. **Frame the question.** Restate the clinical question as PICO: population,
   intervention or exposure, comparator, and outcomes. If the request is
   ambiguous, state the assumptions you are making and ask for clarification
   only when the answer would change materially.
2. **Search and screen.** Prefer systematic reviews, meta-analyses, randomized
   controlled trials, and large prospective cohorts in that order. Record the
   search scope (databases or corpus searched, date range, inclusion criteria)
   in the report. Never claim a database search happened unless tool evidence
   shows it.
3. **Extract verifiable facts.** For every claim capture study design, sample
   size, population, effect estimate with interval, follow-up, and identifier
   (DOI, PMID, or trial registry ID). If an identifier is unavailable, say so
   rather than guessing.
4. **Appraise the evidence.** Apply `references/evidence-grading.md` to assign
   an evidence level and certainty rating. Separate statistical significance
   from clinical importance, and note directness, risk of bias, inconsistency,
   and imprecision.
5. **Synthesize.** Reconcile conflicting findings by design quality, effect
   size, population, and uncertainty. State what the evidence supports, what it
   does not support, and what evidence is missing.
6. **Verify citations.** Give each source an evidence ID (`E1`, `E2`, ...) in an
   `## Evidence table`. Cite claims inline as `[E1]`. Before finalizing, run:

   ```bash
   python scripts/verify_citations.py report.md
   ```

   Fix every reported issue before returning the report.

## Output requirements

Use the structure in `references/report-template.md`:

- **Answer**: direct response with certainty and scope.
- **Evidence table**: one row per source with ID, citation, design, key
  findings, and evidence level.
- **Appraisal**: why the certainty rating is what it is.
- **Uncertainty and gaps**: missing populations, conflicts, and follow-up
  limits.
- **Safety boundary**: state that the output supports clinical reasoning and
  does not replace individualized medical advice or local guidance.

## Guardrails

- Never fabricate a citation, effect estimate, confidence interval, or study
  identifier. Mark unknown fields as `not reported`.
- Do not convert a non-significant result into a positive finding; report the
  interval and the direction of uncertainty.
- Separate risk ratios, odds ratios, and hazard ratios; do not pool them
  arithmetically without an explicit model.
- Remove patient identifiers and protected health information from all outputs.
- If the available evidence is insufficient, return an explicit evidence gap
  instead of filling it with background claims.
