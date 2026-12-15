---
name: clinical-trial-extraction
description: Extract reproducible PICO, effect estimates, and risk-of-bias fields from clinical trial reports while preserving reported uncertainty and identifiers.
license: MIT
compatibility: Requires file reading; no network access is required.
metadata:
  domain: healthcare
  task: trial-extraction
  version: "1.0"
allowed-tools: Read Grep Glob Bash
---

# Clinical Trial Extraction

Use this skill when a clinical trial, abstract, or protocol must be converted
into a structured extraction record for evidence synthesis or quality review.

## Workflow

1. **Identify the source.** Record title, authors, year, journal, DOI/PMID, and
   trial registration ID exactly as reported. Mark any missing identifier as
   `not reported`; never synthesize one.
2. **Extract the study frame.** Capture design, allocation and blinding,
   country or site count, enrollment period, sample size per arm, population,
   intervention, comparator, and follow-up duration.
3. **Extract outcomes faithfully.** For every primary and key secondary
   outcome record the definition, time point, effect measure (RR, OR, HR, MD,
   or RD), point estimate, confidence interval or credible interval, p-value
   if reported, and analysis population (intention-to-treat or per-protocol).
4. **Assess risk of bias.** Use `references/risk-of-bias.md` to rate random
   sequence generation, allocation concealment, blinding, incomplete outcome
   data, selective reporting, and other concerns as low, some concerns, or
   high.
5. **Check internal consistency.** Use the arithmetic checks in
   `references/extraction-checks.md`: arm sizes should sum to the reported
   total, percentages should agree with counts, and the direction of every
   effect estimate should match its narrative description.
6. **Report gaps.** Put unreported fields, ambiguous time points, and
   discrepancies between abstract and full text in a dedicated `Conflicts and
   gaps` section.

## Output format

Return a Markdown table with one row per field and three columns: `Field`,
`Value`, and `Source locator` (section, table, figure, or page). After the
table, add:

- **Risk of bias**: one line per domain with rating and reason.
- **Conflicts and gaps**: unresolved discrepancies or missing data.
- **Extraction confidence**: high, medium, or low with a one-sentence reason.

## Guardrails

- Copy numbers from the source; do not calculate unreported effect estimates.
- Keep confidence intervals attached to every effect estimate.
- Do not mix intention-to-treat and per-protocol results without labeling them.
- Treat any protocol deviation or post-hoc subgroup as exploratory unless the
  source prespecifies it.
- Remove patient identifiers and protected health information.
