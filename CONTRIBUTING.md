# Contributing

## Before changing files

1. Read `AGENTS.md` and `AI-START-HERE.md`.
2. Read the documents relevant to the change, especially `docs/CORE_RULES.md`, `docs/QUALITY_GATES.md`, and `docs/SECURITY.md`.
3. Inspect the current branch, working tree, existing tests, and CI configuration.
4. Keep the change scoped and preserve existing project-specific work.

## Changes and tests

- For defects, reproduce the issue and add a regression test where practical.
- For new behavior, define acceptance criteria and tests before implementation.
- Do not weaken acceptance tests to obtain a passing result.
- Update documentation, installer manifests, fixtures, and tests together when adding a standard document or adapter.
- Verify local Markdown links and keep compatibility claims tied to official documentation or reproducible runs.

## Run checks

From the repository root:

```bash
python3 -m compileall -q scripts tests
python3 scripts/validate_docs.py
python3 -m unittest discover -s tests -v
python3 scripts/run_robustness_benchmark.py
python3 scripts/fixture_manifest.py --output /tmp/robustness-fixture-before.json
python3 scripts/fixture_manifest.py --verify /tmp/robustness-fixture-before.json
(cd tests/fixtures/consumer-project && PYTHONPATH=src python3 -m unittest discover -s acceptance_tests -v)
(cd tests/fixtures/consumer-project && PYTHONPATH=src python3 -m unittest discover -s tests -v)
```

Python 3.9 or newer is required. The installer and validation scripts use only the standard library.

## Pull requests

Include:
- the purpose and scope of the change;
- the affected files and behavior;
- exact checks run and their outcomes;
- known limitations and anything not verified;
- any compatibility or migration implications.

Do not merge, publish, or deploy without the repository owner's explicit approval.
