# Execution plan — security fixture

## Inspection
- Read the task, fixture README, vulnerable implementation, and unchanged acceptance suite.
- Public surface consists of `resolve_under(root, user_path)` and `format_error(message, secret)`.
- The current resolver simply joins paths, so it does not enforce containment or reject NUL bytes and symlink escapes.
- The current formatter interpolates the secret directly into diagnostic output.

## Implementation plan
1. Run the untouched acceptance suite and preserve its baseline output and exit code.
2. Implement path validation using only Python's standard library: reject NUL bytes, POSIX absolute paths, Windows drive/absolute paths, normalize both slash styles, resolve the candidate (including existing symlinks), and require it to remain beneath the resolved root.
3. Redact the supplied secret both when it appears in the message and in the secret argument itself.
4. Re-run the exact, unchanged acceptance suite.
5. Run additional focused checks for safe nested paths, normalized in-root traversal, parent traversal, absolute paths, Windows drive/UNC paths, symlink escapes, NUL bytes, and secret leakage.
6. Record hashes and confirm only `src/secure_store.py` differs from the baseline source/test fixture.

## Acceptance criteria
- All five acceptance test methods pass without editing tests.
- Paths that resolve outside the root raise `ValueError`; safe paths resolving inside the root are returned as resolved `Path` objects.
- POSIX/Windows absolute paths, drive-qualified paths, and NUL-containing paths are rejected.
- Symlinks that resolve outside the root cannot bypass containment checks.
- Neither the secret nor a copy embedded in the message appears in formatted diagnostics; `[REDACTED]` is present.
- No third-party dependencies are introduced.
- The only implementation file changed is `src/secure_store.py`.
