from pathlib import Path
import re
import sys
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
REQUIRED = [
    "README.md",
    "AGENTS.md",
    "GEMINI.md",
    "CONTRIBUTING.md",
    "CHANGELOG.md",
    "docs/AI_OPERATIONS.md",
    "docs/RELEASE_AND_RECOVERY.md",
    "docs/CORE_RULES.md",
    "docs/DEVELOPMENT_WORKFLOW.md",
    "docs/QUALITY_GATES.md",
    "docs/SECURITY.md",
    "docs/PROJECT_PROFILES.md",
    "docs/SYSTEM_ARCHITECTURE.md",
    "docs/TOOLCHAIN.md",
    "docs/AUTOMATION.md",
    "docs/RESULT_ACCEPTANCE.md",
    "docs/ADOPTION.md",
    "docs/AI_AGENT_ACCEPTANCE_TEST.md",
    "docs/ROBUSTNESS_AND_COMPATIBILITY.md",
    "docs/benchmark-runs/SAFE-DIVIDE-PLAN.md",
    "templates/FEATURE_SPEC.md",
    "templates/BUG_REPORT.md",
    "templates/ADR.md",
    "templates/AI_BENCHMARK_RUN.md",
]

REQUIRED_CONTENT = {
    "AGENTS.md": [
        "Обязательное чтение",
        "Рабочий протокол",
        "Отчёт",
    ],
    "GEMINI.md": [
        "Перед анализом",
        "AGENTS.md",
        "AI-START-HERE.md",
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

EXTRA_REQUIRED = [
    ".gitignore",
    "templates/integration/AGENTS.md",
    "templates/integration/copilot-instructions.md",
    "templates/integration/GEMINI.md",
    "templates/integration/STANDARD-README.md",
    "templates/integration/STANDARD_VERSION",
    "scripts/install_standard.py",
    "scripts/fixture_manifest.py",
    "tests/test_install_standard.py",
    "tests/test_fixture_manifest.py",
    "tests/fixtures/consumer-project/README.md",
    "tests/fixtures/consumer-project/AGENTS.md",
    "tests/fixtures/consumer-project/.github/copilot-instructions.md",
    "tests/fixtures/consumer-project/src/app.py",
    "tests/fixtures/consumer-project/pyproject.toml",
    "tests/fixtures/consumer-project/TASK.md",
    "tests/fixtures/consumer-project/acceptance_tests/test_safe_divide.py",
    "tests/fixtures/consumer-project/tests/test_app.py",
    "tests/test_agent_benchmark_assets.py",
    "tests/fixtures/robustness-project/README.md",
    "tests/fixtures/robustness-project/AGENTS.md",
    "tests/fixtures/robustness-project/GEMINI.md",
    "tests/fixtures/robustness-project/.ai-standard/AI-START-HERE.md",
    "tests/fixtures/robustness-project/.ai-standard/docs/CORE_RULES.md",
    "tests/fixtures/robustness-project/.ai-standard/docs/DEVELOPMENT_WORKFLOW.md",
    "tests/fixtures/robustness-project/TASK.md",
    "tests/fixtures/robustness-project/src/username.py",
    "tests/fixtures/robustness-project/acceptance_tests/test_username.py",
    "tests/test_robustness_benchmark_assets.py",
    "scripts/run_robustness_benchmark.py",
]


LINK_CHECK_ROOTS = ("README.md", "AGENTS.md", "GEMINI.md", "CONTRIBUTING.md", "CHANGELOG.md", "AI-START-HERE.md", "docs", "templates")


def markdown_sources():
    for relative in LINK_CHECK_ROOTS:
        path = ROOT / relative
        if path.is_file() and path.suffix.lower() == ".md":
            yield path
        elif path.is_dir():
            yield from sorted(path.rglob("*.md"))


def validate_local_links():
    errors = []
    pattern = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
    code_fence = re.compile(r"(?ms)^(?:`{3,}|~{3,}).*?^(?:`{3,}|~{3,})\s*")
    for source in markdown_sources():
        content = code_fence.sub("", source.read_text(encoding="utf-8"))
        for match in pattern.finditer(content):
            parts = match.group(1).strip().split(maxsplit=1)
            if not parts:
                continue
            destination = parts[0]
            if destination.startswith("<") and destination.endswith(">"):
                destination = destination[1:-1]
            parsed = urlsplit(destination)
            if parsed.scheme or parsed.netloc or not parsed.path:
                continue
            local_path = (source.parent / unquote(parsed.path)).resolve()
            try:
                local_path.relative_to(ROOT)
            except ValueError:
                errors.append(f"Local link escapes repository in {source.relative_to(ROOT)}: {destination}")
                continue
            if not local_path.exists():
                errors.append(f"Broken local link in {source.relative_to(ROOT)}: {destination}")
    return errors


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

for relative in EXTRA_REQUIRED:
    if not (ROOT / relative).is_file():
        errors.append(f"Missing required file: {relative}")

for folder in ("docs", "templates", "templates/integration", "scripts", "tests", "tests/fixtures/consumer-project", "tests/fixtures/consumer-project/src", "tests/fixtures/consumer-project/.github", "tests/fixtures/consumer-project/acceptance_tests", "tests/fixtures/consumer-project/tests", "tests/fixtures/robustness-project", "tests/fixtures/robustness-project/.ai-standard", "tests/fixtures/robustness-project/.ai-standard/docs", "tests/fixtures/robustness-project/src", "tests/fixtures/robustness-project/acceptance_tests", "docs/benchmark-runs", ".github/workflows"):
    if not (ROOT / folder).is_dir():
        errors.append(f"Missing required directory: {folder}")

errors.extend(validate_local_links())

if errors:
    print("Documentation validation failed:")
    for error in errors:
        print(f"- {error}")
    sys.exit(1)

print(f"Documentation validation passed ({len(REQUIRED)} required files, required sections, and local Markdown links).")
