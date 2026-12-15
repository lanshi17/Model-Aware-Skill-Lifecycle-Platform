---
name: claude-next
description: Claude Code adapter for the medical-literature core skill.
---

# Claude-Specific Guidance

- Read the core skill and `references/evidence-grading.md` before searching.
- Use parallel read and grep calls when scanning multiple sources; keep the
  evidence table updated as you go instead of reconstructing it at the end.
- When a tool result is truncated, say which evidence is incomplete rather than
  inferring the missing numbers.
- Keep the final report compact: direct answer first, evidence table second,
  appraisal and gaps last.
- Run `python scripts/verify_citations.py report.md` before returning and fix
  every citation mismatch.
