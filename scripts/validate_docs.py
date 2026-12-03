from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
REQUIRED = [
    "README.md",
    "AGENTS.md",
    "docs/CORE_RULES.md",
    "docs/DEVELOPMENT_WORKFLOW.md",
    "docs/QUALITY_GATES.md",
    "docs/SECURITY.md",
    "docs/PROJECT_PROFILES.md",
    "docs/AI_OPERATIONS.md",
    "docs/RELEASE_AND_RECOVERY.md",
    "templates/FEATURE_SPEC.md",
    "templates/BUG_REPORT.md",
    "templates/ADR.md",
]

REQUIRED_CONTENT = {
    "AGENTS.md": [
        "Обязательное чтение",
        "Рабочий протокол",
        "Отчёт",
    ],
    "docs/AI_OPERATIONS.md": [
        "Git и GitHub",
        "Несколько ИИ-агентов",
        "Бюджет и платные ресурсы",
        "Внешние действия и разрешения",
    ],
    "docs/RELEASE_AND_RECOVERY.md": [
        "Подготовка выпуска",
        "Резервные копии",
        "Откат и инциденты",
    ],
}

errors = []
for relative in REQUIRED:
    path = ROOT / relative
    if not path.is_file():
        errors.append(f"Missing required file: {relative}")
        continue
    content = path.read_text(encoding="utf-8").strip()
    if not content:
        errors.append(f"Empty required file: {relative}")
    if not content.startswith("# "):
        errors.append(f"Expected a top-level Markdown heading in: {relative}")
    for marker in REQUIRED_CONTENT.get(relative, []):
        if marker not in content:
            errors.append(f"Missing required section '{marker}' in: {relative}")

for folder in ("docs", "templates", "scripts", ".github/workflows"):
    if not (ROOT / folder).is_dir():
        errors.append(f"Missing required directory: {folder}")

if errors:
    print("Documentation validation failed:")
    for error in errors:
        print(f"- {error}")
    sys.exit(1)

print(f"Documentation validation passed ({len(REQUIRED)} required files and required sections).")
