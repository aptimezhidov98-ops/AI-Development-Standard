# AI-Development-Standard

Before making changes, read `.ai-standard/AI-START-HERE.md` and the relevant documents in `.ai-standard/docs/`.

Apply the single instruction-priority order in the "Instruction priority" section of `.ai-standard/docs/CORE_RULES.md`: system and platform constraints; applicable law and mandatory safety requirements; owner-approved requirements and local project instructions; this standard; the AI's own heuristics. More specific lower-level rules may supplement, but must not override higher-level requirements. For conflicts at the same level, choose the safer option and ask the project owner when the conflict affects product meaning, cost, data, or irreversible actions.

Inspect the existing codebase and uncommitted changes before editing. Keep changes minimal and scoped. Do not claim tests, builds, or device checks that were not actually run. Do not merge or close pull requests, modify the main branch, publish, or deploy without explicit owner approval.

At completion, report changed files, commands and checks actually performed, results, known risks, and anything not verified.
