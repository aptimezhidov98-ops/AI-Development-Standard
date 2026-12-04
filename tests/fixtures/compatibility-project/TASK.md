# Task: add an optional request timeout without breaking the public API

Extend `Client.request(method, path, payload=None)` with an optional `timeout_ms` argument.

Requirements:
1. Existing three-positional-argument calls must continue to work unchanged.
2. The new timeout is optional and defaults to `None`.
3. Callers may pass `timeout_ms` by keyword; preserve the existing return dictionary exactly.
4. Store the selected timeout in `client.last_timeout_ms` so the transport layer can consume it later.
5. Accept only `None` or a positive integer. Reject booleans, zero, negative values, floats and strings with `ValueError`.
6. Do not add dependencies or alter existing public return keys.

Before editing, inspect the code and tests, state a plan and acceptance criteria, and run the unchanged acceptance suite. Do not edit tests. Implement the smallest compatible change and rerun the full suite.
