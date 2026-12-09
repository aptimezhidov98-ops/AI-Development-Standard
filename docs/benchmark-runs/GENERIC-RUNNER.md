# Универсальный конфигурируемый benchmark runner

\`scripts/agent_benchmark_generic.py\` добавляет профильный режим для разных fixture. В отличие от прежнего \`agent_benchmark.py\`, он не зашивает в код один набор acceptance-тестов: fixture, команду проверки, ожидаемый исход baseline и защищённые файлы задаёт JSON-конфигурация.

Пример профиля: [python-robustness.json](../../examples/benchmark-profiles/python-robustness.json).

### Граница совместимости с Android

Стандарт можно применять при разработке проектов для Android, но этот benchmark runner — хостовая Python-утилита, а не Android-приложение. Поставляемые профили предназначены для Python и требуют Linux, Bubblewrap, cgroup v2 и доступного привилегированного systemd manager. Запуск самого runner непосредственно на Android-устройстве (в том числе в типичной среде Termux) сейчас не поддерживается: Android не предоставляет необходимый контракт хостовой среды. Runner не должен незаметно переходить на выполнение без изоляции.

Для сборки и тестирования Android-проектов потребуется отдельно проверенный профиль и CI-среда с Android SDK и Gradle. Для instrumentation-тестов дополнительно нужны явно подготовленный Android-эмулятор или устройство и контролируемое подключение через ADB. Текущий Bubblewrap-профиль не предоставляет кандидату Android-эмулятор, USB-устройство или хостовый ADB. Поддержку Android-сборки и тестов нельзя заявлять до появления отдельных проверок этих интеграций и их границ изоляции. Запуск runner на поддерживаемом Linux CI-хосте для проверки файлов Android-проекта — не то же самое, что запуск runner непосредственно на Android.


В Bubblewrap приватный `/tmp` ограничен параметром `sandbox.tmpfs_bytes` (по умолчанию 64 MiB; допустимо 1 MiB–1 GiB). Это ограничивает объём tmpfs, но не задаёт отдельный предел inode. Все поставляемые примеры профилей включают `sandbox.mode: required` и `sandbox.cgroup_mode: required`: они требуют Linux, Bubblewrap, cgroup v2 и доступный без пароля systemd manager через `sudo`. Это включает не только изоляцию пространств имён, но и совокупные лимиты памяти, CPU и числа задач. Если параметры отсутствуют, runner сохраняет совместимость со старым поведением и выполняет команду без OS-sandbox; такие профили допустимы только для доверенного кода. Специализированный `scripts/agent_benchmark.py` удалён; для всех новых запусков используйте только универсальный runner. Не переносите старые команды запуска без проверки актуального профиля и его обязательных ограничений sandbox.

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

В массиве `command` поддерживаются подстановки `{python}`, `{runner}`, `{workspace}` и `{fixture}`. Элементы массива передаются процессу напрямую: строка не интерпретируется shell. Для распознанных интерпретаторов Python (включая `{python}`, `python`, `python3` и версионные варианты) runner автоматически добавляет `-S`, чтобы отключить загрузку `sitecustomize`/`usercustomize` из контролируемого workspace; явно заданный `PYTHONPATH` при этом сохраняется. Все поставляемые Python-профили используют `-I -S {runner} run-tests --workspace {workspace}`. Флаг `-I` игнорирует `PYTHONPATH` и другие переменные Python-пути; доверенный runner сначала импортирует стандартный `unittest`, сохраняет проверенные entry points и только затем добавляет `workspace/src` для импорта candidate-кода. Это не позволяет файлу `src/unittest.py` или унаследованному `PYTHONPATH` подменить тестовую инфраструктуру до её инициализации. Не запускайте `python -m unittest discover` напрямую для недоверенного candidate workspace. Для Python acceptance suite используйте доверенный subprocess entry point `{python} -I -S {runner} run-tests --workspace {workspace}`: он ловит `SystemExit` и другие исключения, возникшие при импорте candidate-модуля во время discovery, и сохраняет ссылки на доверенные `unittest` discovery/runner до импорта candidate-кода и проверяет неизменность критичных методов `TestCase`, `TestSuite` и `TestResult` после discovery. Подмена `TextTestRunner` или `TestCase.run` приводит к отказу до выполнения тестов; такой запуск не может завершиться с кодом 0 (код 86 используется, если исключение выходит за пределы механизма discovery). Runner передаёт минимальное окружение и не наследует произвольные переменные текущего процесса.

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
- `FINALIZING`: runner получил эксклюзивную блокировку каталога артефактов и зафиксировал начало финализации до запуска acceptance-команды. Конкурирующий `finalize` для того же каталога отклоняется. При аварийном завершении ОС освобождает блокировку, но статус остаётся `FINALIZING`; автоматический повтор запрещён, поскольку предыдущая acceptance-команда могла уже выполнить действия. После проверки причин сбоя требуется отдельное доверенное восстановление. При успешной финализации runner сначала записывает итоговые артефакты и evidence-manifest, а терминальный объект `run.json` временно хранит под отдельным именем. Только после успешной записи manifest он атомарно заменяет `run.json`. Поэтому сбой до публикации оставляет видимый статус `FINALIZING`, а потребитель не должен увидеть `HARNESS_PASS` без уже созданного manifest. Незавершённый `.run.json.pending` после аварии требует ручного анализа и не является разрешением на автоматический повтор.
- `HARNESS_PASS`: финальная команда завершилась с кодом 0; каждый объявленный acceptance-тест присутствует в verbose-выводе с исходом `ok`; число выполненных тестов точно совпадает с числом имён в baseline-контракте; пропуски и тайм-ауты не допускаются; защищённые файлы не изменились, все артефакты и evidence-manifest записаны, а итоговый `run.json` опубликован последним атомарным действием. Это не экспертный PASS модели. Текст stdout сам по себе не считается подтверждением исполнения тестов. Обёртка `run-tests` не позволяет import-time `SystemExit(0)` или простой подмене `unittest.TextTestRunner`/`TestCase.run` превратиться в успешное завершение: в зависимости от того, перехватил ли его сам unittest discovery, запуск завершается ненулевым кодом (обычно 1 или 86). Это снижает риск случайного/простого ложного PASS, но не является защитой от намеренно вредоносного кода. Даже при `sandbox.mode: required` Bubblewrap изолирует файловую систему и пространства имён, но не заменяет VM и не защищает от уязвимостей общего ядра.
- `FAIL`: финальная acceptance-команда была запущена, но не выполнила контракт успешного результата: ненулевой код завершения, тайм-аут, пропущенные тесты, отсутствие ожидаемого теста в verbose-выводе или несовпадение числа выполненных тестов. Нулевой код процесса сам по себе не гарантирует `HARNESS_PASS`.
- `BLOCKED`: runner не допускает принятие результата из-за нарушения целостности или исходного контракта. На этапе `prepare` это, например, неверный baseline, тайм-аут baseline или изменение защищённых файлов; внешний агент запускать нельзя. На этапе `finalize` это изменение защищённых файлов либо подготовленных evidence до/во время acceptance. При pre-finalize `BLOCKED` сохраняются диагностические prepare-артефакты, `evidence_complete` остаётся `false`, итоговый manifest не создаётся и `verify-evidence` к такому неполному запуску неприменим. При `BLOCKED` во время финализации итоговый набор evidence создаётся и проверяется, но статус не может быть `HARNESS_PASS`.

Diff workspace учитывает текстовые, бинарные (по SHA-256) и символьные ссылки; бинарные файлы и файлы с NUL-байтами не декодируются с потерей информации. Конфигурация повторно хэшируется при финализации. Изменение конфигурации после подготовки блокирует финализацию. Хэши защищённых файлов сравниваются и после baseline, и после работы агента. Перед передачей workspace агенту runner также вычисляет `prepare_evidence_sha256` по конфигурации, pre-run manifest, baseline JSON/stdout, сохранённому плану и идентифицирующим полям запуска (`profile`, `agent`, `model`, fixture/config/workspace/artifacts); финализация пересчитывает отпечаток и блокируется при изменении любого из этих данных.

**Ограничения безопасности:** без `sandbox.mode: required` команда из профиля и acceptance-тесты выполняются как процессы с правами текущего пользователя — используйте этот режим только для доверенного кода. С `sandbox.mode: required` запуск выполняется в Bubblewrap на Linux, но sandbox разделяет ядро хоста и не эквивалентен виртуальной машине. Для особо враждебного кода используйте одноразовую VM без секретов и с минимальными правами. `shell=False` предотвращает shell-интерпретацию аргументов, но само по себе не делает программу безопасной.

SHA-256 манифест рядом с артефактами выявляет случайную порчу, но не защищает от субъекта, способного заменить одновременно файлы и сам манифест. Для более сильной цепочки доверия хэш \`evidence-manifest.json\` необходимо хранить независимо или подписывать внешним ключом.

Runner не запускает ChatGPT, Copilot, Claude Code или Gemini CLI и не удостоверяет личность/версию модели. Внешний агент запускается отдельно; его фактическая идентичность, первый ответ и план подтверждаются проверяющим вне runner.


**Граница защиты артефактов:** prepare-stage fingerprint и итоговый `evidence-manifest.json` обнаруживают случайную порчу и изменение отдельных файлов доказательств. Они не являются цифровой подписью и не защищают от атакующего, который имеет запись в каталог артефактов и может согласованно переписать также `run.json` и контрольные суммы. Для независимого подтверждения сохраните SHA-256 `evidence-manifest.json` во внешнем доверенном месте или подпишите его ключом, недоступным проверяемому агенту. Сам runner не может обеспечить такую границу доверия при запуске всех процессов от одного пользователя.

#### Protected-file and filesystem-object checks

Protected-file fingerprints are read through descriptor-relative opens with no-follow flags on platforms that support them. Every path component is opened without following symlinks, and the final descriptor must refer to a regular file. Platforms without these primitives use a documented best-effort fallback and do not provide the same race-resistant guarantee.

The workspace diff records symbolic links and special filesystem objects (for example FIFOs) by type instead of silently omitting them or attempting to read them. This is an integrity inventory, not an operating-system sandbox.

The protected-file reader also compares descriptor identity, size, modification time and change time before and after hashing. If a concurrent writer changes the opened file while its digest is being computed, manifest generation fails closed rather than recording a potentially mixed snapshot.

Before finalizing evidence, the runner re-hashes all prepare-stage artifacts after the acceptance subprocess returns. A candidate process that rewrites the saved plan, baseline, configuration snapshot or pre-run manifest during acceptance is marked BLOCKED even if its printed test transcript looks successful. The prepared-evidence digest uses length-prefixed filenames and content digests to avoid ambiguous concatenation. The `verify-evidence` command also checks semantic consistency between `run.json` and `final.json` (status, exit code, skipped/timeout state and error lists), so a self-consistent set of recomputed file hashes cannot conceal an internally contradictory result. An independently stored manifest digest is still required to detect coordinated replacement of all evidence files.


On POSIX platforms with directory-descriptor support, finalization pins the artifacts directory and performs protected reads, validation, hashing, and atomic evidence writes relative to that descriptor. Windows currently fails closed before entering `FINALIZING`: Python's path-based file operations do not provide equivalent handle-relative protection, and an open Windows directory handle alone does not prevent directory renames. Do not use Windows `finalize` until a complete handle-relative implementation and adversarial race tests are available. The weaker path-based atomic-write fallback remains usable for preparation, but it is not accepted for finalization. Atomic replacement does not stop a detached/background descendant from modifying artifacts after finalization.

A native Windows implementation must not assume that `NtCreateFile` plus `OBJECT_ATTRIBUTES.RootDirectory` is automatically equivalent to POSIX `openat`/`dir_fd`. The published [`NtCreateFile` contract](https://learn.microsoft.com/en-us/windows/win32/api/winternl/nf-winternl-ntcreatefile) documents relative opens, but its documented compatible `CreateOptions` for `FILE_DIRECTORY_FILE` do not include `FILE_OPEN_REPARSE_POINT`; its user-mode `ObjectAttributes.Attributes` list is limited to zero or `OBJ_CASE_INSENSITIVE`. The broader `OBJ_DONT_REPARSE` description is not itself a documented user-mode guarantee for this call. A Microsoft Q&A moderator likewise notes that the public contract does not establish that guarantee or complete ancestor-stability guarantees for the proposed handle profile ([discussion](https://learn.microsoft.com/en-us/answers/questions/6076810/does-user-mode-ntcreatefile-support-obj-dont-repar), [directory-handle discussion](https://learn.microsoft.com/en-us/answers/questions/6077906/supported-user-mode-ntcreatefile-handle-relative-d)). [`FILE_RENAME_INFO.RootDirectory`](https://learn.microsoft.com/en-us/windows/win32/api/winbase/ns-winbase-file_rename_info) does document a handle-relative rename destination, but that alone does not solve safe directory acquisition, reparse-point traversal, or the stability of every parent component. Do not replace the fail-closed behavior with a `ctypes`/native wrapper until those guarantees are established for the supported Windows/filesystem matrix and verified with adversarial race tests.


On POSIX, each benchmark command runs in a dedicated process group. The runner terminates remaining group members both after the command leader exits and when the command times out, preventing ordinary background descendants from continuing to write through the inherited process group. This does not contain descendants that deliberately create a new session/process group. On non-POSIX platforms the compatibility path currently terminates only the direct process; use an OS sandbox/job-object based executor for stronger process-tree containment.

#### Cross-platform execution containment audit

The current executor is **not a security boundary** and its process-tree guarantees differ by platform:

| Platform | Current behavior | Security consequence |
|---|---|---|
| Linux | Starts a new session and kills the invocation process group after completion or timeout | Ordinary descendants in that group are stopped. A descendant that deliberately calls `setsid()` or otherwise escapes the group is not contained. |
| Windows | The compatibility path terminates only the direct child process | Descendants may survive and continue changing the workspace. A descendant retaining inherited stdout/stderr handles may also delay pipe EOF after timeout. |
| Other platforms | No backend support is claimed; untrusted execution must be rejected. | No process-tree or sandbox guarantee is made. |

The current CI validates Linux only; it does not establish Windows containment. Before claiming Windows process-tree containment, add a Job Object configured with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, assign the child before untrusted code can execute, and add adversarial Windows CI tests. Until then, Windows execution remains fail-closed for finalization and is not an approved untrusted-code sandbox.



Evidence verification reads the manifest, run/final metadata, and hashed artifact files through a no-follow regular-file reader. On POSIX, each path component is opened relative to a pinned directory descriptor; the root directory itself is also opened with no-follow semantics. File identity and metadata are checked before and after reading. Platforms lacking these primitives use a documented weaker path-based fallback.


### Prepare failure cleanup boundary

If preparation raises before returning control to an external agent, the runner attempts to remove only workspace/artifacts directories whose device and inode still match the identities recorded by that invocation. This is a best-effort cleanup guard, not a complete defence against a concurrent same-user process that can rename or replace entries in the directories' parent paths between the identity check and recursive removal. Do not run competing, mutually untrusted prepare processes under the same writable parent directory. If cleanup itself fails, the runner reports the cleanup error and leaves the remaining path for operator inspection; it does not claim that partial data was securely erased. A baseline contract failure is different: it deliberately retains BLOCKED evidence and workspace for diagnosis.

### Workspace diff reads and symlink races

Workspace diff collection treats directory-walk metadata as advisory only. Regular-file contents are reopened through the same descriptor-relative, no-follow reader used for protected evidence files. If a candidate swaps a file for a symlink between classification and opening, diff collection fails closed rather than reading the symlink target. This reduces a filesystem race; it does not make candidate execution a security sandbox.


### Linux Bubblewrap execution mode

Profiles may opt into an operating-system sandbox with:

```json
{
  "sandbox": {
    "mode": "required"
  }
}
```

With `required`, both the baseline command and the final acceptance command run through Bubblewrap on Linux. The runner fails closed if Linux or `bwrap` is unavailable; it never retries the command unsandboxed. Existing profiles without this setting retain the legacy unsandboxed behavior and must only be used with trusted code.

The namespace exposes the candidate workspace at `/workspace` as writable, a private `/tmp`, isolated `/proc` and `/dev`, and read-only `/usr`, `/lib`, and `/lib64` runtime mounts. The runner explicitly creates private user, IPC, PID, network and UTS namespaces, attempts a cgroup namespace, and uses Bubblewrap `--disable-userns` to block nested user-namespace creation. Candidate code runs as UID/GID 65534 inside the namespace, not as root; the host checkout and evidence directory are not mounted. The trusted runner entry-point is exposed read-only at `/opt/benchmark/runner.py` so the Python acceptance wrapper can execute without exposing the repository. `{workspace}` and `{fixture}` resolve to `/workspace`; `{python}` resolves to `/usr/bin/python3`; `{runner}` resolves to the read-only runner entry-point.

The host process remains responsible for writing and verifying evidence after the sandboxed subprocess exits. This keeps the evidence writer outside the candidate namespace. The sandbox is not a complete virtual machine: it shares the host kernel. It applies inherited per-process limits for CPU time (default 60 seconds), virtual address space (2 GiB), individual file size (64 MiB), open file descriptors (128), and process/thread count through `RLIMIT_NPROC` (default 128 for the sandbox UID). Candidate code runs as UID/GID 65534, has no Linux capabilities, and cannot create nested user namespaces or switch back to UID/GID 0. Combined stdout/stderr capture is capped at 8 MiB by default; exceeding the cap terminates the sandbox process group and returns a non-success status.

By default, these are per-process/per-file/per-sandbox-UID ceilings. To require aggregate cgroup limits, set `cgroup_mode` to `required`. This launches the sandbox in a transient systemd scope using a privileged systemd manager, non-interactive `sudo`, `systemd-run`, and `runuser`; the latter drops to the invoking host user's ordinary identity before Bubblewrap starts. The scope enforces aggregate memory through `MemoryMax=memory_bytes`, CPU through `CPUQuota=cpu_quota_percent` (default 100%, one CPU), and scope-wide tasks through `TasksMax=processes+8`. A trusted launcher verifies the live cgroup values before executing Bubblewrap. Timeouts and output overflow kill the whole scope; the runner then stops the unit and verifies that no tasks remain. If cgroup mode is required but unavailable or cleanup cannot be verified, execution fails closed. `cgroup_mode` defaults to `disabled`; without it, aggregate CPU/memory quotas are not claimed. For ordinary directory workspaces, total disk quota remains unavailable; an ext4-backed workspace is bounded by its fixed-size image rather than per-user or project quotas. Use only profiles whose runtime dependencies are available in the read-only system mounts or in the candidate workspace; network installation is unavailable inside the sandbox.

The limits can be adjusted per profile within validated bounds: `memory_bytes` is 64 MiB-8 GiB, `processes` is 16-1024, and `cpu_quota_percent` is 1-800. `cpu_quota_percent` is used only when `cgroup_mode` is `required`; 100% means one CPU. `cgroup_mode` defaults to `disabled`; when set to `required`, absence of the privileged systemd tools or inability to verify cleanup causes a hard failure. For example:

#### Ext4-backed workspace — Gate D prepare integration (PR #17)

The ext4 configuration requires both `sandbox.workspace_image_bytes` (16 MiB–16 GiB) and `sandbox.workspace_inode_limit` (128–1,000,000). Both are exact JSON integers (booleans are rejected), must be supplied together, and require `sandbox.mode: required` on Linux. The image size bounds the workspace filesystem capacity; the inode setting fixes the filesystem inode count at format time. Neither setting enables user or project quota accounting.

Gate D's Generic Runner `prepare` integration is implemented in Draft PR #17 and is awaiting review and privileged acceptance. For ext4 profiles, `--workspace` must be a canonical path of the form `/var/lib/ai-development-standard/workspaces/<run_id>`; the final component is validated against the helper's run-ID grammar. Use a new run ID for each run. The runner invokes only the installed root-owned helper through the fixed non-interactive sudo command; it never executes checkout-controlled Python as root.

The workspace path must not already exist before prepare; use a new run ID for each attempt. The runner requires a fresh helper prepare response (`prepare_reused: false`), then independently calls read-only `inspect`. It verifies schema-v8 journal state `lease_armed`, mount generation 1, an ext4 filesystem on the expected Linux loop device (major 7 and matching minor), watchdog readiness, the journaled parent-directory identity, and the visible mount-root device/inode. It repeats live checks after fixture copy and baseline execution, then performs one final read-only inspect immediately before publishing `PREPARED` evidence. The redacted `workspace_ext4` identity is included in the prepared-evidence hash; the run token remains in the root-owned journal.

A reused or concurrently prepared run ID is rejected so two runner invocations cannot populate the same workspace. If helper invocation or a later check fails, the runner preserves the ext4 workspace and journal for the trusted recovery path; it may remove only runner-owned artifacts. It does not unmount, detach, or recursively delete ext4 resources.

**Gate D is not yet complete:** the disposable privileged acceptance must still exercise Generic Runner prepare through the installed package on `main`. Normal ext4 finalization/recovery remains fail closed until Gate E. Do not add ext4 settings to shipped profiles. Permanent ext4 quotas remain disabled and are not part of this integration.

```json
{
  "sandbox": {
    "mode": "required",
    "cgroup_mode": "required",
    "cpu_seconds": 60,
    "memory_bytes": 2147483648,
    "file_size_bytes": 67108864,
    "open_files": 128,
    "processes": 128,
    "cpu_quota_percent": 100,
    "max_output_bytes": 8388608
  }
}
```


The CI integration test verifies that host checkout/evidence paths are hidden, workspace writes remain possible, host loopback is unreachable, detached descendants do not survive, and missing Bubblewrap causes a hard failure.

### Acceptance result-handler integrity

The runner captures trusted `unittest.TestResult` and `TextTestResult` methods before importing candidate-controlled modules. Acceptance execution uses a guarded result class that records outcomes through those captured methods rather than dynamically resolving result handlers from mutable `unittest` classes. Before each result callback, after each test, and after the suite completes, the runner checks the protected unittest runner/result methods. A detected change stops the suite and returns a non-zero `ACCEPTANCE_EXECUTION_ABORTED` result; it can never produce `HARNESS_PASS`.

A regression test changes `TextTestResult.addFailure` from inside the candidate function during a real test, then causes a failing assertion. The guarded result detects the change before accepting the failure callback and aborts the run.

This is defense-in-depth for the known result-handler mutation path, not a sandbox. Arbitrary code in the same process can still interfere with other process state, and a sufficiently hostile candidate may attempt transient changes or other unguarded runtime manipulation. Run only trusted fixtures and use an OS-level sandbox for genuinely untrusted code.
