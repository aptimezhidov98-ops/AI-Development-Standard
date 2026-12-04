# Live regression benchmark report — 2026-12-04

**Result: PASS for this specific run (7/7 acceptance tests).**

- Execution mode: live isolated execution by ChatGPT; no external model API.
- Baseline: six of seven acceptance methods failed against the deliberately fragile parser; the existing summary/empty-input cases passed.
- Final: all seven unchanged acceptance tests passed.
- Focused checks passed for physical line numbering across blank lines, redaction of untrusted row contents, textual booleans, overflow to infinity, malformed field counts, numeric whitespace, and unchanged summary behavior.
- The acceptance test file's SHA-256 was identical before and after implementation.
- Only `src/report.py` changed in the isolated implementation workspace.
- No third-party dependencies were used.

This report records one concrete run. It is not a statistical claim about general model reliability.
