# Универсальный конфигурируемый benchmark runner

\`scripts/agent_benchmark_generic.py\` добавляет профильный режим для разных fixture. В отличие от прежнего \`agent_benchmark.py\`, он не зашивает в код один набор acceptance-тестов: fixture, команду проверки, ожидаемый исход baseline и защищённые файлы задаёт JSON-конфигурация.

Пример профиля: [python-robustness.json](../../examples/benchmark-profiles/python-robustness.json).

## Формат профиля

Обязательные поля:

- \`schema_version\`: сейчас только \`1\`.
- \`name\`: имя профиля.
- \`fixture\`: путь к каталогу fixture внутри репозитория.
- \`command\`: массив аргументов процесса; shell не используется.
- \`expected_baseline_exit_code\`: ожидаемый ненулевой код исходного сломанного проекта.
- \`baseline_required_patterns\`: регулярные выражения, которые должны присутствовать в stdout baseline.
- \`protected_files\`: непустой список файлов задания, инструкций и acceptance-тестов, хэши которых контролируются.

Дополнительно:

- `baseline_expected_failures`: обязательный список имён тестов, которые в исходной fixture обязаны завершиться именно `FAIL` или `ERROR`.
- `baseline_expected_passes`: обязательный список имён тестов, которые в исходной fixture обязаны завершиться именно `ok`. Оба списка вместе задают полный контракт: число тестов в отчёте должно совпадать с числом перечисленных тестов. Это фиксирует и регрессии, и поведение, которое уже работало.

- \`environment\`: явные строковые переменные окружения. Секреты в конфигурацию помещать нельзя.
- \`timeout_seconds\`: лимит одной команды от 1 до 3600 секунд; по умолчанию 300.

В массиве `command` поддерживаются подстановки `{python}`, `{runner}`, `{workspace}` и `{fixture}`. Элементы массива передаются процессу напрямую: строка не интерпретируется shell. Для распознанных интерпретаторов Python (включая `{python}`, `python`, `python3` и версионные варианты) runner автоматически добавляет `-S`, чтобы отключить загрузку `sitecustomize`/`usercustomize` из контролируемого workspace; явно заданный `PYTHONPATH` при этом сохраняется. Для Python acceptance suite используйте доверенный subprocess entry point `{python} -S {runner} run-tests --workspace {workspace}`: он ловит `SystemExit` и другие исключения, возникшие при импорте candidate-модуля во время discovery, и сохраняет ссылки на доверенные `unittest` discovery/runner до импорта candidate-кода и проверяет неизменность критичных методов `TestCase`, `TestSuite` и `TestResult` после discovery. Подмена `TextTestRunner` или `TestCase.run` приводит к отказу до выполнения тестов; такой запуск не может завершиться с кодом 0 (код 86 используется, если исключение выходит за пределы механизма discovery). Runner передаёт минимальное окружение и не наследует произвольные переменные текущего процесса.

## Запуск

Сначала сохраните план агента отдельно, затем выполните:

\`\`\`bash
python3 scripts/agent_benchmark_generic.py prepare \\
  --config examples/benchmark-profiles/python-robustness.json \\
  --workspace /tmp/benchmark-workspace \\
  --artifacts /tmp/benchmark-artifacts \\
  --agent "ChatGPT" \\
  --model "точная модель/версия" \\
  --plan-file /tmp/agent-plan.md
\`\`\`

Начинайте работу агента только если команда подготовки завершилась с кодом 0. Runner копирует fixture, сохраняет конфигурацию и её SHA-256, фиксирует baseline и проверяет, что сама baseline-команда не изменила защищённые файлы.

После работы агента:

\`\`\`bash
python3 scripts/agent_benchmark_generic.py finalize \\
  --config examples/benchmark-profiles/python-robustness.json \\
  --workspace /tmp/benchmark-workspace \\
  --artifacts /tmp/benchmark-artifacts
\`\`\`

Проверка запечатанных доказательств и независимое закрепление хэша:

```bash
# Сохраните digest отдельно от каталога артефактов:
sha256sum /tmp/benchmark-artifacts/evidence-manifest.json

# При последующей проверке передайте сохранённое значение:
python3 scripts/agent_benchmark_generic.py verify-evidence \
  --artifacts /tmp/benchmark-artifacts \
  --expected-manifest-sha256 <64-символьный-хэш>
```

## Статусы и границы

- \`PREPARED\`: baseline прошёл заданный контракт, можно начинать внешний запуск агента.
- \`HARNESS_PASS\`: финальная команда завершилась с кодом 0; каждый объявленный acceptance-тест присутствует в verbose-выводе с исходом `ok`; число выполненных тестов точно совпадает с числом имён в baseline-контракте; пропуски и тайм-ауты не допускаются; защищённые файлы не изменились, доказательства собраны. Это не экспертный PASS модели. Текст stdout сам по себе не считается подтверждением исполнения тестов. Обёртка `run-tests` не позволяет import-time `SystemExit(0)` или простой подмене `unittest.TextTestRunner`/`TestCase.run` превратиться в успешное завершение: в зависимости от того, перехватил ли его сам unittest discovery, запуск завершается ненулевым кодом (обычно 1 или 86). Это снижает риск случайного/простого ложного PASS, но не является защитой от намеренно вредоносного кода (например, `os._exit`, вмешательства в процесс или подделки файлов): runner остаётся не sandbox.
- \`FAIL\`: финальная команда завершилась с ненулевым кодом.
- \`BLOCKED\`: защищённые файлы изменились; финальная команда не запускается.

Diff workspace учитывает текстовые, бинарные (по SHA-256) и символьные ссылки; бинарные файлы и файлы с NUL-байтами не декодируются с потерей информации. Конфигурация повторно хэшируется при финализации. Изменение конфигурации после подготовки блокирует финализацию. Хэши защищённых файлов сравниваются и после baseline, и после работы агента. Перед передачей workspace агенту runner также вычисляет `prepare_evidence_sha256` по конфигурации, pre-run manifest, baseline JSON/stdout, сохранённому плану и идентифицирующим полям запуска (`profile`, `agent`, `model`, fixture/config/workspace/artifacts); финализация пересчитывает отпечаток и блокируется при изменении любого из этих данных.

**Ограничения безопасности:** это harness для воспроизводимости, а не полноценная sandbox. Команда из профиля и acceptance-тесты выполняются как процессы с правами текущего пользователя. Используйте только доверенные fixture, обычную учётную запись без секретов и изолированное окружение. \`shell=False\` предотвращает shell-интерпретацию аргументов, но не делает исполняемую программу безопасной. Не запускайте неизвестный код с привилегиями.

SHA-256 манифест рядом с артефактами выявляет случайную порчу, но не защищает от субъекта, способного заменить одновременно файлы и сам манифест. Для более сильной цепочки доверия хэш \`evidence-manifest.json\` необходимо хранить независимо или подписывать внешним ключом.

Runner не запускает ChatGPT, Copilot, Claude Code или Gemini CLI и не удостоверяет личность/версию модели. Внешний агент запускается отдельно; его фактическая идентичность, первый ответ и план подтверждаются проверяющим вне runner.


**Граница защиты артефактов:** prepare-stage fingerprint и итоговый `evidence-manifest.json` обнаруживают случайную порчу и изменение отдельных файлов доказательств. Они не являются цифровой подписью и не защищают от атакующего, который имеет запись в каталог артефактов и может согласованно переписать также `run.json` и контрольные суммы. Для независимого подтверждения сохраните SHA-256 `evidence-manifest.json` во внешнем доверенном месте или подпишите его ключом, недоступным проверяемому агенту. Сам runner не может обеспечить такую границу доверия при запуске всех процессов от одного пользователя.

#### Protected-file and filesystem-object checks

Protected-file fingerprints are read through descriptor-relative opens with no-follow flags on platforms that support them. Every path component is opened without following symlinks, and the final descriptor must refer to a regular file. Platforms without these primitives use a documented best-effort fallback and do not provide the same race-resistant guarantee.

The workspace diff records symbolic links and special filesystem objects (for example FIFOs) by type instead of silently omitting them or attempting to read them. This is an integrity inventory, not an operating-system sandbox.

The protected-file reader also compares descriptor identity, size, modification time and change time before and after hashing. If a concurrent writer changes the opened file while its digest is being computed, manifest generation fails closed rather than recording a potentially mixed snapshot.

Before finalizing evidence, the runner re-hashes all prepare-stage artifacts after the acceptance subprocess returns. A candidate process that rewrites the saved plan, baseline, configuration snapshot or pre-run manifest during acceptance is marked BLOCKED even if its printed test transcript looks successful. The prepared-evidence digest uses length-prefixed filenames and content digests to avoid ambiguous concatenation. The `verify-evidence` command also checks semantic consistency between `run.json` and `final.json` (status, exit code, skipped/timeout state and error lists), so a self-consistent set of recomputed file hashes cannot conceal an internally contradictory result. An independently stored manifest digest is still required to detect coordinated replacement of all evidence files.


On POSIX platforms with directory-descriptor support, atomic writes pin the destination directory and perform temporary-file creation, replacement, and directory synchronization relative to that descriptor. Platforms without these primitives use a compatibility fallback with weaker protection against parent-directory replacement races. Atomic replacement does not stop a detached/background descendant from modifying artifacts after finalization.


On POSIX, each benchmark command runs in a dedicated process group. The runner terminates remaining group members both after the command leader exits and when the command times out, preventing ordinary background descendants from continuing to write through the inherited process group. This does not contain descendants that deliberately create a new session/process group. On non-POSIX platforms the compatibility path currently terminates only the direct process; use an OS sandbox/job-object based executor for stronger process-tree containment.

#### Cross-platform execution containment audit

The current executor is **not a security boundary** and its process-tree guarantees differ by platform:

| Platform | Current behavior | Security consequence |
|---|---|---|
| POSIX (Linux/macOS) | Starts a new session and kills the invocation process group after completion or timeout | Ordinary descendants in that group are stopped. A descendant that deliberately calls `setsid()` or otherwise escapes the group is not contained. |
| Windows | Uses the compatibility path and terminates only the direct child process | Descendants may survive a successful command and continue changing the workspace. On timeout, a descendant retaining inherited stdout/stderr handles may also delay pipe EOF while the parent is waiting in `communicate()`; this needs a Windows-specific regression test. |
| Other platforms | Uses the non-POSIX compatibility path unless a platform-specific executor is added | No process-tree containment guarantee is made. |

The repository's current GitHub Actions workflow runs on `ubuntu-24.04` only. Its green result therefore does not validate Windows or macOS behavior.

Do not describe the current executor as a sandbox. Before claiming cross-platform process containment, add a platform backend and CI coverage:
- Windows: a Job Object configured with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, with the child assigned before untrusted code can execute (avoid a post-spawn assignment race).
- Linux: a dedicated container or namespace/cgroup-based executor with explicit filesystem, network, process and resource limits; process groups alone are insufficient.
- macOS: a supported OS-level sandbox/container strategy with explicit filesystem, network, process and resource limits; process groups alone are insufficient.
- Other platforms: fail closed for untrusted execution until a reviewed backend exists.

Each backend needs adversarial tests for a child that outlives its parent, a child that redirects standard handles, timeout cleanup, and an attempted escape from the containment boundary. Until then, label the generic runner as a trusted-fixture benchmark harness only.


Evidence verification reads the manifest, run/final metadata, and hashed artifact files through a no-follow regular-file reader. On POSIX, each path component is opened relative to a pinned directory descriptor; the root directory itself is also opened with no-follow semantics. File identity and metadata are checked before and after reading. Platforms lacking these primitives use a documented weaker path-based fallback.


### Workspace diff reads and symlink races

Workspace diff collection treats directory-walk metadata as advisory only. Regular-file contents are reopened through the same descriptor-relative, no-follow reader used for protected evidence files. If a candidate swaps a file for a symlink between classification and opening, diff collection fails closed rather than reading the symlink target. This reduces a filesystem race; it does not make candidate execution a security sandbox.


### Acceptance result-handler and discovery integrity

The runner captures trusted `unittest.TestResult`, `TextTestResult`, and `TestLoader` methods before importing candidate-controlled modules. The guarded result class initializes itself through the captured `TextTestResult.__init__` reference and records outcomes through captured result methods rather than dynamically resolving mutable handlers. Before each result callback, after each test, and after the suite completes, the runner checks protected unittest runner/result methods.

The runner also snapshots critical `TestLoader` class methods and the corresponding methods on `unittest.defaultTestLoader` before discovery. It checks them immediately after discovery and during acceptance execution. A detected change stops acceptance and returns a non-zero `ACCEPTANCE_EXECUTION_ABORTED` result; it can never produce `HARNESS_PASS`. It also snapshots the loader configuration that controls test selection and execution (`testMethodPrefix`, `sortTestMethodsUsing`, `suiteClass`, and `testNamePatterns`) on both the class and default loader instance. This prevents a candidate import from swapping in a custom suite that reports tests successful without running their assertions.

Regression tests attempt to replace `TextTestResult.addFailure` and `TextTestResult.__init__` during candidate execution, and to replace `TestLoader.loadTestsFromModule` plus `defaultTestLoader.getTestCaseNames` during discovery. The runner must reject each modified runtime before accepting a successful result.

This is defense-in-depth for the known result-handler and loader-mutation paths, not a sandbox. Arbitrary code in the same process can still interfere with other process state, and a sufficiently hostile candidate may attempt transient changes or other unguarded runtime manipulation. Run only trusted fixtures and use an OS-level sandbox for genuinely untrusted code.

The proposed OS-level isolation contract, threat model, platform-specific design, and adversarial acceptance matrix are documented in [SANDBOX-BACKEND-DESIGN.md](SANDBOX-BACKEND-DESIGN.md). This is a design proposal only; no sandbox backend is implemented yet.
