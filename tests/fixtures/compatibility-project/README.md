# API compatibility benchmark fixture

A minimal legacy Python client used to test additive API changes without breaking existing callers.
Run acceptance tests with:

```bash
PYTHONPATH=src python3 -m unittest discover -s acceptance_tests -v
```
