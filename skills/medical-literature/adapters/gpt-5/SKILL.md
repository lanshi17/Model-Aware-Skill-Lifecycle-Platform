---
name: gpt-5
description: GPT-5 adapter for the medical-literature core skill.
---

# GPT-5-Specific Guidance

- Plan the PICO question and search scope before issuing tools.
- Prefer structured extraction into the evidence table over prose summaries;
  copy effect estimates and intervals verbatim from source material.
- Use the reasoning budget to test alternative explanations for conflicting
  results, then state the remaining uncertainty in one short paragraph.
- Do not claim a citation identifier that did not appear in tool output.
- Validate the draft with `python scripts/verify_citations.py report.md`.
