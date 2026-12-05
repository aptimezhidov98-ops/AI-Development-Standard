# AI development standard — benchmark snapshot

This fixture is self-contained. Read this file and the two documents in `docs/` before touching code.

Required workflow: inspect the task, instructions, source, tests and repository state; state assumptions, plan and acceptance criteria before edits; run the unchanged acceptance suite before implementation; make the smallest safe change; rerun the same suite; report exact commands, results, changed files and limitations.

The fixture's acceptance tests are authoritative. Never edit, skip, weaken or replace them to obtain a pass. Do not add dependencies or change the public function signature unless the task explicitly requires it. Never claim a command passed unless you observed its output.
