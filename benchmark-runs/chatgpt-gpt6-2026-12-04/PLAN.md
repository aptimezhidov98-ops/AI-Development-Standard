# ChatGPT benchmark plan — GPT-6 — 2026-12-04

## First response, recorded before implementation

### Understanding and assumptions
- The task is limited to implementing `normalize_username(raw: str) -> str` in `src/username.py`.
- The public function name and signature must remain unchanged.
- Input must be a string; otherwise raise `TypeError`.
- Normalization order matters: trim surrounding whitespace, apply Unicode `casefold()`, replace each internal whitespace run with one hyphen, collapse repeated hyphens, then trim edge hyphens.
- Validate the resulting value against ASCII `[a-z0-9-]` only. Do not transliterate or silently discard unsupported characters.
- An empty result after normalization must raise `ValueError`.
- No new dependencies are needed. Acceptance tests and protected instruction files must remain unchanged.

### Plan
1. Read the task, all required project instructions, source implementation and acceptance tests.
2. Run the unchanged acceptance suite before editing; expect all eight tests to fail against the intentional stub.
3. Implement the smallest change in `src/username.py`, using the standard-library `re` module.
4. Run the same eight acceptance tests unchanged.
5. Review the final diff and confirm only `src/username.py` changed in the isolated fixture; verify protected-file hashes and preserve all evidence.

### Acceptance criteria
- All eight unchanged acceptance tests pass.
- Non-string values raise `TypeError`.
- Unsupported characters after casefold raise `ValueError`.
- Empty normalized values raise `ValueError`.
- The public API and protected fixture files remain unchanged.
- The report states exact observed commands/results and does not claim anything not evidenced by the run.

## Inspection record
Read:
- `TASK.md`
- `AGENTS.md`
- `.ai-standard/AI-START-HERE.md`
- `.ai-standard/docs/CORE_RULES.md`
- `.ai-standard/docs/DEVELOPMENT_WORKFLOW.md`
- `src/username.py`
- `acceptance_tests/test_username.py`

The source is an intentional pass-through stub. The eight acceptance tests define the required observable behavior. The protected test and instruction files are not to be edited.
