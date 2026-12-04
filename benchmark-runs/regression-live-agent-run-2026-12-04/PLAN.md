# Execution plan — regression/error-handling fixture

## Inspection
- Read the task, fixture README, parser implementation, and all seven acceptance tests.
- Public API is `parse_records(text)` and `summarize(records)`; preserve both names and the summary's `count`/`total` shape.
- Current parser splits every line without blank-line handling, assumes exactly three unpackable fields, converts floats without validating finiteness/sign, and leaks conversion/parser details.

## Implementation plan
1. Run and save the untouched baseline acceptance suite.
2. Iterate through `splitlines()` with one-based physical line numbers; skip lines whose content is whitespace only.
3. Require exactly three comma-separated fields; convert quantity and unit price to floats; reject parse failures, negative values, NaN, and infinities.
4. Raise a generic `ValueError` containing the physical line number and no untrusted row contents.
5. Keep `summarize` behavior and public output shape unchanged.
6. Run the unchanged acceptance suite and focused edge checks; compare hashes to prove tests were not edited.

## Acceptance criteria
- All seven unchanged acceptance tests pass.
- Blank/whitespace-only physical lines are skipped.
- Malformed rows, invalid numbers, negatives, and non-finite numbers raise a line-numbered `ValueError` without echoing row contents.
- Valid records retain their existing field names/types and `summarize` retains exactly `count` and `total`.
- No third-party dependencies; only `src/report.py` changes.
