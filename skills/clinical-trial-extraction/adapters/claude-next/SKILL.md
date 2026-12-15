---
name: claude-next
description: Claude Code adapter for the clinical-trial-extraction core skill.
---

# Claude-Specific Guidance

- Read the core skill, `references/extraction-fields.md`, and
  `references/risk-of-bias.md` before opening the trial report.
- Extract fields directly from tables and figures when available; record the
  table or figure locator next to each value.
- Keep a running discrepancy list while reading so abstract and full-text
  mismatches are not lost.
- Return the field table first, then risk-of-bias ratings, conflicts, and the
  extraction confidence rating.
