# PROJECT STATUS — актуальная контрольная точка

**Дата:** 2026-12-06  
**Назначение:** короткая рабочая сводка для ИИ и владельца. Исторические записи сохранены ниже; архив открывать только при необходимости.

## Актуальная проверенная контрольная точка

- PR #13 — Draft/open; ветка `feat/linux-bwrap-runner-integration`; base/main SHA: `be1a64777b1b85d1520908ff04589e49f7b5df49`. Merge/release/deploy не выполнялись.
- Последний проверенный кодовый HEAD: `49398b8b55ac59b32ee56956d41ec54bf0095034`. На нём Validate standard run #47635222698 и Linux sandbox probe run #47635222650 завершились SUCCESS.
- Validate standard выполнил 396 unit-тестов: SUCCESS. Documentation validation: SUCCESS (24 обязательных файла, раздела и локальные Markdown-ссылки). Windows finalization-lock job: SUCCESS. Linux sandbox probe на Ubuntu 24.04: SUCCESS.
- Предыдущие live integration проверки включают реальный systemd watchdog expiry с ext4, cleanup durable ext4 workspace image, bounded tmpfs systemd scope, loop allocation/mount и watchdog cleanup. Они не являются end-to-end recovery remount.
- Schema v8: обязательные `workspace.target_device/target_inode`, строгая валидация, descriptor-relative no-follow capture/verification, проверка mountpoint replacement и parent identity backing image. Schema v7 продолжает watchdog cleanup/post-exit до `recovery_required`, но не может переходить в recovery inspection/remount без target identity.
- Cross-run ownership lock: `.workspace-ownership.lock` в защищённом state directory; inventory всех журналов через strict validators; fail-closed при malformed/corrupt journal; резервирование workspace/image paths с проверкой cross-category collisions, parent-directory entries и observed inode aliases. Global lock берётся перед per-run lifecycle lock. Non-`complete` журналы, включая `blocked`, сохраняют reservation; только `complete` освобождает его.
- Read-only schema-v8 recovery inspection actor реализован: `scripts/recovery_inspection.py::inspect_recovery_workspace()`. Проверяет workspace parent/target, image parent/file, точный существующий loop device, отсутствие старого mount в recorded namespace, watchdog quiescence, candidate scope emptiness и cross-run ownership. Не монтирует и не изменяет ресурсы.
- Recovery remount actor реализован с unit-тестами: `scripts/recovery_remount.py::remount_recovery_workspace()`. Повторно проверяет prerequisites под global-before-per-run lock, закрепляет target fd, использует только записанный loop, сохраняет intent до mount и подтверждает новую mount generation. После ошибки после kernel mount не выполняет rollback; оставляет intent для reconciliation.
- Schema-v8 initial journal constructor: `create_initial_workspace_journal()` фиксирует target/parent workspace identity и image-parent identity, проверяет отсутствие image destination, создаёт и перечитывает обратно strict v8 journal до image/loop/filesystem/mount side effects.
- **Intent-first image primitives реализованы:** `create_sparse_image()` создаёт и fsyncs пустой bounded image без mkfs; `format_image()` форматирует только закреплённый image inode после durable `filesystem_format_intent`, сохраняет image при ошибке для reconciliation; `verify_formatted_image()` остаётся отдельной проверкой. Старый `create_image()` сохранён как compatibility helper.
- Аудит runner call sites подтвердил: `agent_benchmark_generic.py prepare/finalize` — baseline/final acceptance harness, не controller внешнего AI-agent процесса; ext4 lifecycle call sites там отсутствуют. Не смешивать эти trust domains. Нужен отдельный controller-owned workspace lifecycle orchestrator.
- На проверенном кодовом HEAD добавлены 5 image-stage tests; все 396 unit tests прошли.
- **Ограничение:** privileged live end-to-end recovery-remount test и production runner integration ещё не реализованы. Отдельные Linux probes проверяют нижележащие mount/loop/systemd/watchdog primitives, но не полный recovery actor.
- Следующий этап: dedicated controller-owned workspace prepare orchestrator, отдельный от `agent_benchmark_generic.py`. Он должен композиционно выполнить journal constructor, sparse image creation, format intent/mkfs/verification, loop attach, fd-pinned mount, watchdog lease arm и независимое подтверждение точной lease identity. Не запускать внешний agent. При неоднозначности сохранять journal/image/mount и блокировать.
- Ещё не завершены: dedicated workspace lifecycle orchestrator и prepare reconciliation; privileged live recovery-remount integration и crash injection; freeze/snapshot/restore orchestration; generic runner prepare/finalize integration. Workspace quota остаётся выключенной.
- Не объявлять recovery или workspace quota production-ready до завершения перечисленных этапов и полного CI на одном HEAD.

## Источник истины

- Репозиторий: [AI-Development-Standard](https://github.com/aptimezhidov98-ops/AI-Development-Standard)
- Ветка: `feat/linux-bwrap-runner-integration`
- PR: [#13 — Draft, open](https://github.com/aptimezhidov98-ops/AI-Development-Standard/pull/13)
- Проверенный кодовый HEAD: `49398b8b55ac59b32ee56956d41ec54bf0095034`
- CI: [Linux sandbox probe #47635222650](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/47635222650) — SUCCESS; [Validate standard #47635222698](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/47635222698) — SUCCESS.
- Более поздние коммиты в этой контрольной точке обновляют только документацию; перед следующим этапом сверить их фактический HEAD и CI.
- `main`: `be1a64777b1b85d1520908ff04589e49f7b5df49` (не изменён).

Перед каждым новым этапом заново сверяйте branch, PR, HEAD, изменённые файлы и CI. Нижележащая историческая часть документа не заменяет новую проверку.

## Цель и неизменяемые ограничения

Проект создаёт универсальный стандарт разработки ПО с ИИ: инструкции, адаптеры клиентов, профили, установщик, benchmark/evidence pipeline, sandbox и lifecycle управления недоверенным кодом.

- Не ослаблять защитные проверки, тесты и fail-closed поведение ради сокращения кода или ускорения CI.
- Не удалять исторические доказательства и решения без подтверждённой причины.
- Не выполнять merge, release, deploy и изменения `main` без отдельного разрешения владельца.
- Не объявлять компонент готовым на основании документации или unit-тестов, если live integration и соответствующая проверка не выполнены.
- Workspace quota, end-to-end recovery и production readiness не считать реализованными.

## Candidate adapter foundation — 2026-12-06

Добавлены `scripts/candidate_adapter.py` и `tests/test_candidate_adapter.py`. На точном HEAD `9df5e958d63b70e4a9ba286717e2a35b564dfd05` CI прошёл: 307 tests, 7 skipped; Linux live probe и Windows finalization lock SUCCESS.

Подтверждённая область реализации:
- frozen `CandidateLaunchSpec` и pure builder без запуска процессов, доступа к секретам, systemd или journal;
- проверка абсолютного установленного executable, SHA-256 fingerprint через no-follow fd и контроль метаданных во время чтения;
- канонический argv SHA-256, ограничения размера и credential-like argument guardrails;
- разрешение рабочего каталога строго внутри workspace, включая запрет symlink escape;
- только имена environment variables, без чтения значений; common host/credential names запрещены;
- bounded deadline/output limits.

Это не launcher и не CLI adapter. Версия executable пока задаётся доверенной конфигурацией и не проверяется самостоятельно. Будущий launcher обязан повторно проверить executable fingerprint непосредственно перед запуском. Heuristic guardrails не могут распознать произвольное секретное значение; секреты не должны попадать в argv вообще. Journal-locked lifecycle actors и запись launch intent/start/stop уже реализованы; не реализованы реальный CLI launcher, process supervision, credential broker, egress proxy и tool-process isolation.

## Подтверждённая реализация

- Универсальный runner: `scripts/agent_benchmark_generic.py`.
- `scripts/agent_benchmark_generic.py` содержит действующий Linux Bubblewrap launcher; `scripts/sandbox_backend.py` пока только типизированный контракт и fake для тестов, не production backend.
- `scripts/process_scope.py` — read-only cgroup-v2 observer с общим hardened reader для exact systemd scope paths; candidate call path использует те же descriptor-relative/no-follow primitives.
- `scripts/candidate_process_scope.py` — отдельные candidate-scope availability preflight, read-only observer и quiescer. Quiescer требует schema-v6/v7 LifecycleSession с durable stop intent; вызывающий actor обязан держать общий per-run lifecycle lock.
- Systemd lease inspection/quiescence: `scripts/systemd_lease.py`.
- Ext4 image, journal, loop/mount primitives: `scripts/ext4_workspace_helper.py`.
- Candidate scope identity helper: `scripts/candidate_scope.py`; он выводит unit name, `/system.slice/<unit>` cgroup path и Description fingerprint из run ID/token. Raw token не включается в Description.
- `scripts/workspace_snapshot.py` реализует проверенные inventory/snapshot primitives из первого задания lifecycle plan, но пока не подключён к finalizer/watchdog/recovery. Это не означает, что snapshot/restore lifecycle реализован.
- Schema v5, v6 и v7 journal formats валидируются отдельно; schema v7 добавляет durable `lease_arm_intent` и требует записи точной lease identity до systemd side effect. Автоматической миграции нет.
- Контракты: [candidate execution](docs/benchmark-runs/CANDIDATE-AGENT-EXECUTION-CONTRACT.md), [agent adapter protocol](docs/benchmark-runs/AGENT-ADAPTER-PROTOCOL.md), [schema v6](docs/benchmark-runs/CANDIDATE-JOURNAL-SCHEMA-V6.md), [schema v7](docs/benchmark-runs/CANDIDATE-JOURNAL-SCHEMA-V7.md), [ext4 recovery](docs/benchmark-runs/EXT4-WORKSPACE-RECOVERY-CONTRACT.md).
- Детальный план: [ext4 workspace lifecycle plan](docs/superpowers/plans/2026-12-05-ext4-workspace-quota.md).

## Открытые задачи — не считать выполненными

1. Реализовать внешний controller/recovery actor после watchdog service exit: независимо подтвердить inactive exact timer/service и отсутствие pending jobs; только затем перевести `watchdog_lease_stop_intent → watchdog_lease_stopped → recovery_required`. Далее сверить exact image/loop/mount identity и восстановление данных; неоднозначные состояния остаются BLOCKED.
2. Подключить `workspace_snapshot.py` и freeze/snapshot/restore к общему finalizer/recovery lifecycle: write barrier, durable verified snapshot, точные atomic rename/parent fsync и проверка восстановленного дерева.
3. Добавить полную crash-injection matrix вокруг каждого journal write и systemd/filesystem side effect, включая service-exit/recovery boundary, loop reuse, mount-generation replacement, disk-full, inode exhaustion и snapshot corruption.
4. Интегрировать lifecycle с generic runner prepare/finalize только после recovery/snapshot проверки. Workspace quota остаётся выключенной в shipped profiles.
5. Controller-owned CLI launcher, credential broker, egress proxy и tool-process isolation — отдельный будущий этап; они не являются основанием объявлять текущий non-CLI lifecycle завершённым.


## Controller-owned adapter protocol — 2026-12-06

Добавлен `docs/benchmark-runs/AGENT-ADAPTER-PROTOCOL.md`. Документ фиксирует trust domains, vendor-neutral adapter contract, credential broker/proxy gate, раздельную сетевую границу агента и shell/tool processes, workspace isolation, lifecycle ordering и критерии допуска CLI.

Конкретный CLI пока не выбран. Ни один агент не запускается; API credentials, network egress, shell execution boundary, реальный launcher и watchdog/recovery wiring не реализованы. Journal-backed candidate lifecycle actors готовы, но сами по себе не запускают агент. Не обходить эти gates передачей ключа в environment или ослаблением существующего Bubblewrap runner.

## Schema v7 lease-arm intent and systemd actor — 2026-12-06

На точном code HEAD `06c7f2933b7911e1c4a1cfdbe243748df0800d48` реализованы schema v7 и controller-owned systemd lease-arm actor:
- `mounted → lease_arm_intent → lease_armed`; прямой переход `mounted → lease_armed` запрещён.
- `systemd_lease_identity()` выводит точную timer/service pair из run ID и token.
- `assert_systemd_lease_available()` до записи intent проверяет отсутствие точных unit names и pending jobs.
- `arm_systemd_lease()` сначала сохраняет intent и проверяет durable readback, затем вызывает systemd-run и независимо проверяет unit properties, trigger relationship, ExecStart, root identity и отсутствие pending jobs.
- `reconcile_systemd_lease_arm()` может продолжить работу из durable intent: при отсутствии обеих units создаёт только ту же пару; при наличии обеих проверяет их точную конфигурацию. Частичная пара, pending job, fired/failed/ambiguous state оставляют журнал в intent и не приводят к широкому cleanup.
- Системная служба запускается с минимальным окружением; delay ограничен диапазоном 60 секунд — 7 дней.
- Схемы v5/v6 сохранены отдельно, автоматической миграции нет; candidate lifecycle actors принимают v6/v7.

Проверки на точном HEAD: 337 tests, 8 skipped; Validate standard и Windows finalization lock SUCCESS. Privileged Ubuntu 24.04 live test действительно создал v7 timer/service pair, проверил её через systemd, остановил точную пару и зафиксировал stopped state. Linux sandbox probes также SUCCESS.

**Ещё не реализованы:** watchdog expiry handler, который выполняется внутри service и безопасно останавливает только timer, quiesces candidate scope и размонтирует точный ext4 mount; controller recovery actor, snapshot/restore orchestration и полная crash-injection matrix. Watchdog service не должен останавливать сам себя во время собственной работы. Workspace quota остаётся выключенной.

## Candidate-scope observer/quiescer — 2026-12-05

На code HEAD 52e75e1779cb6fb2451ab0e64b6f15465beed6ef реализованы:
- Preflight до launch intent: существующий unit, pending job или cgroup path трактуется как collision; существующий scope не принимается за свой.
- Read-only observation: точный derived unit/ControlGroup, run-bound Description fingerprint, Slice, KillMode, SendSIGKILL, Delegate, systemd jobs, cgroup.events, cgroup.procs и cgroup.threads.
- Повторная проверка systemd state/jobs после cgroup observation; fail-closed на изменении состояния, symlink, malformed data, missing ancestor, pending job и contradictory population.
- Quiescer принимает только schema-v6/v7 LifecycleSession с durable candidate_stop_intent/watchdog_candidate_stop_intent; caller обязан удерживать общий per-run lock. После systemctl stop выполняется независимая повторная проверка.
- Live Ubuntu 24.04 probe: дочерний процесс с новой session пережил завершение родительского процесса, остался в exact candidate cgroup и был остановлен вместе со scope.

Не реализованы: controller-owned adapter/launcher, вызовы observer/quiescer из watchdog/recovery actors, recovery actor, полный crash-injection matrix и workspace quota. Workspace quota остаётся выключенной.

## CI и оптимизация — 2026-12-05

В рабочей ветке выполнены три точечных изменения CI:
1. Удалён отдельный push-триггер Linux sandbox probe: на PR этот же специализированный workflow выполняется один раз, без дублирующего push-запуска.
2. Полный набор repository unit tests в Linux sandbox workflow запускается только при ручном `workflow_dispatch`; для каждого PR полный набор уже выполняет `Validate standard`. Специализированные Linux/live probes сохранены.
3. `PROJECT_STATUS.md` исключён из path filter Linux sandbox probe. Это предотвращает запуск probe в будущих PR, где меняется только контрольная документация. В текущем PR #13 Linux workflow всё ещё запускается при новых commits, поскольку совокупный diff самого PR уже содержит sandbox-файлы, совпадающие с path filter. `Validate standard` остаётся обязательной проверкой.
4. В привилегированном Linux workflow повторный запуск всех mocked/unit-тестов ext4 и systemd заменён запуском только трёх live integration tests: двух `real_loop` и одного `real_systemd`. Полный набор этих unit-тестов по-прежнему запускается в `Validate standard`.

Изменения проверены на указанном выше точном code/workflow HEAD и CI runs. На этом HEAD live-проверки прошли: ext4 — 2/2, systemd — 1/1; основной набор тестов и Windows finalization lock также прошли. Защитные проверки и сами тесты не удалялись.

Аудит и оптимизация текущего набора модулей, тестов и документации завершены. Следующий этап разработки — candidate-scope observer/quiescer; подтверждённые пункты аудита не открывать повторно без нового основания.

## Аудит и оптимизация репозитория

- Историческая контрольная точка до этого краткого формата: [PROJECT_STATUS_HISTORY.md](docs/archive/PROJECT_STATUS_HISTORY.md). Архив сохраняется, но не должен загружаться целиком при каждом продолжении.
- Проверка дерева на контрольном HEAD: 119 файлов; все 52 пути, которые требует `scripts/validate_docs.py`, существуют.
- Проверены основные runtime-модули `scripts/`, импорты и назначение тестов: подтверждённых неиспользуемых импортов или безопасных кандидатов на удаление пока не найдено. Проверенные модули используют стандартную библиотеку Python; отдельный production dependency manifest в дереве не обнаружен.
- `sandbox_backend.py` и `workspace_snapshot.py` пока не имеют production caller, но оба прямо предусмотрены документацией/планом как незавершённые интеграционные примитивы; удалять их как мусор нельзя. `candidate_scope.py` используется валидацией schema v6; `fixture_manifest.py` остаётся отдельной CLI-утилитой и имеет собственные тесты.
- Проверка `scripts/validate_docs.py` и успешный CI подтверждают обязательные документы и локальные Markdown-ссылки. Документы SANDBOX-BACKEND-DESIGN, CANDIDATE-JOURNAL-SCHEMA-V6 и EXT4-WORKSPACE-RECOVERY-CONTRACT согласуются в главном: контракт/fake не является production backend, schema v6 не является агентным launcher, snapshot/restore и recovery actors остаются незавершёнными.
- Найдено и устранено дублирование привилегированных CI-прогонов ext4/systemd. Остальные крупные файлы содержат значимую логику или adversarial tests; сокращать их только по размеру нельзя.
- Проверены пересечения тестов runner/sandbox, systemd lease/process observer, workspace inventory/snapshot, journal v5/v6 и fixture manifest. Похожие проверки сохранены там, где они защищают разные границы или публичные API; подтверждённых безопасных массовых удалений тестов/fixtures не найдено.
- Исправлен регрессионный тест detached descendant: прежний `start_new_session=True` делал последующий `setsid()` недостижимым; теперь тест подтверждает успешное создание новой сессии handshake-файлом и проверяет, что sandbox завершает потомка. На code HEAD `712bf5e` тест прошёл в полном наборе: 257 passed, 6 skipped.
- Повторяющаяся в `load_config()` и `run_command()` проверка sandbox settings вынесена в общую `_validate_sandbox_settings()` с единым `_SANDBOX_LIMITS`. Обе точки входа продолжают выполнять проверку; диапазоны, значения по умолчанию и fail-closed поведение сохранены.
- Аудит модулей, зависимостей, тестов и документации завершён для текущего состояния репозитория. Подтверждённых неиспользуемых runtime-модулей и безопасных массовых удалений тестов/fixtures не найдено; повторять аудит без новых изменений или конкретного дефекта не требуется.
- Повторяющиеся правила непрерывной сверки сведены к каноническому разделу 11 `AI-START-HERE.md`; `DEVELOPMENT_WORKFLOW.md` и `QUALITY_GATES.md` ссылаются на него. Сами требования сохранены, устранено только дублирование текста.
- Код, тесты, fixtures и исторические доказательства в ходе аудита не удалялись.

## Правило продолжения

Сначала сверить реальный GitHub state и найти первый незавершённый пункт выше. Не повторять уже подтверждённые этапы без нового основания. Кратко сообщать: подтверждено / осталось / следующий шаг.


## Journal-first candidate launch intent — 2026-12-06

Добавлены:
- `scripts/candidate_lifecycle.py` — controller-owned pre-launch preparation;
- `tests/test_candidate_lifecycle.py` — проверки порядка preflight, schema-v6 state, workspace binding, executable revalidation, journal race и readback failure.

Функция требует schema-v6 `lease_armed`, сверяет workspace с journal, повторно строит immutable launch spec и перепроверяет fingerprint executable, выводит scope unit из run identity, вызывает availability preflight до записи, затем сохраняет `candidate_launch_intent` с точной revision и проверяет readback.

Это не launcher: процесс не запускается, systemd-run не вызывается, секреты не читаются. Вызвавшая сторона обязана удерживать общий per-run lifecycle lock. Ошибка readback после записи означает неоднозначное, возможно уже durable состояние; запускать агент или повторять операцию вслепую запрещено.

Проверено на точном HEAD `2aecab9f6acf3b6950116a1727a5714a85355a0d`: Validate standard SUCCESS (316 tests, 7 skipped; Windows finalization lock SUCCESS), Linux sandbox probe SUCCESS. Новый интеграционный тест подтвердил работу через настоящий `LifecycleSession` и schema-v6 journal. Этот этап подтверждён; внешний CLI launcher и последующие lifecycle actors остаются незавершёнными.

- Интеграционный тест `test_real_lifecycle_session_persists_intent_through_schema_v6_journal` использует настоящий `lifecycle_session`, проходит полный путь создания schema-v6 журнала до `lease_armed`, записывает launch intent и повторно читает durable journal после выхода из lock. На HEAD `2aecab9f6acf3b6950116a1727a5714a85355a0d` тест прошёл в общем наборе: 316 tests, 7 skipped.


## Candidate lifecycle start/stop actors — 2026-12-06

Добавлены в `scripts/candidate_lifecycle.py`:
- `mark_candidate_started(session)`: проверяет только scope, выведенный из неизменяемой candidate identity в schema-v6 journal; записывает `candidate_started` только если systemd scope активен и cgroup populated.
- `stop_candidate(session)`: сначала durable `candidate_stop_intent`, затем вызывает существующий exact-scope quiescer; `candidate_stopped` записывается только после независимого подтверждения empty cgroup. При ошибке quiescence durable stop intent сохраняется для последующей сверки/повторного завершения.

Новые тесты проверяют активность/population перед started, порядок stop-intent → quiesce → stopped, восстановление из stop-intent и сохранение stop-intent при ошибке quiescence.

Проверено на точном HEAD `a6fbfb737f0ac2aec25218e1d439f95c5542cef1`: Validate standard SUCCESS (321 tests, 7 skipped; Windows finalization lock SUCCESS), Linux sandbox probe SUCCESS. Эти actors управляют только журналом и уже созданным scope. Они не запускают внешний CLI и не обрабатывают credentials/network.


## Текущая контрольная точка — 2026-12-06

- Фактический PR #13 HEAD: `774c02ca9a12674e9271bde05e9adc220ca2284f`, ветка `feat/linux-bwrap-runner-integration`, PR остаётся Draft/open.
- На этом точном HEAD обе проверки завершились SUCCESS: Validate standard #47578276957 и Linux sandbox probe #47578276948. Windows finalization lock также SUCCESS; Linux live probes, включая ext4 orphan-mount watchdog probe и v7 systemd lease creation/quiescence, SUCCESS.
- Schema-v7 lease creator/reconciler уже реализованы в `scripts/systemd_lease.py`; повторно их не реализовывать.
- Важно: live ext4 watchdog probe в CI — отдельный shell helper. Он не является production watchdog actor и не вызывает journal-bound candidate lifecycle.
- Следующий этап: production watchdog expiry actor. До изменения кода определить и протестировать подтверждение фактического срабатывания timer, корректную обработку race из `lease_arm_intent`, durable expiry intent, exact candidate-scope quiescence, exact-generation ext4 unmount и штатный выход watchdog service без самостановки.
- После этого: controller recovery actor, freeze/thaw + verified snapshot/restore, crash-injection matrix. Workspace quota остаётся выключенной.
- Не начинать реализацию watchdog до согласования переходов schema-v7 и зависимостей между systemd_lease, candidate_lifecycle и ext4 helper; не ослаблять существующие v5/v6 contracts.


## Watchdog timer-fire proof primitives — 2026-12-06

На точном code HEAD `5517cb0782e94352bdb6a28a018fbd364db1b64b` добавлены в `scripts/systemd_lease.py`:

- `inspect_fired_watchdog_invocation()`: отдельная read-only проверка требует ненулевой `LastTriggerUSecMonotonic`, точного `MainPID` текущего процесса и совпадения systemd `InvocationID` с переменной окружения процесса. Дополнительно повторно проверяются точная timer/service pair, trigger relationship, ExecStart argv, root identity, ControlGroup и отсутствие pending jobs.
- `stop_watchdog_timer_for_current_invocation()`: сначала повторяет всю проверку, останавливает только точный timer, затем независимо подтверждает inactive timer и что та же watchdog service продолжает работать с теми же MainPID/InvocationID. Остановка собственного service не вызывается.

Добавлены тесты на отсутствие/нулевое/некорректное время срабатывания, несовпадение PID и InvocationID, неактивную service, pending jobs и запрет останавливать собственную service.

Проверки на точном HEAD:
- Validate standard #47579528826 — SUCCESS; основной набор — 342 tests, включая новые тесты; документационные проверки и consumer-project tests также SUCCESS.
- Windows finalization lock — SUCCESS.
- Linux sandbox probe #47579528814 — SUCCESS; все privileged live probes SUCCESS, включая ext4, systemd lease и candidate scope. Полный набор unit tests в этом workflow штатно пропущен, поскольку он уже выполняется в Validate standard.

**Граница этапа:** это только доказательство срабатывания таймера и безопасная остановка таймера. Production watchdog expiry actor ещё не реализован: durable `watchdog_expiry_intent`, candidate quiescence, exact-generation ext4 unmount, service-exit reconciliation и crash-injection matrix остаются открытыми. Workspace quota остаётся выключенной.

Следующий шаг: связать эти проверенные примитивы с schema-v7 journal под одним `lifecycle_session` lock и добавить actor-level crash/retry tests. Затем добавить настоящий privileged live test production actor; существующий shell watchdog probe не считать доказательством actor.


## Watchdog timer-only activation guard — 2026-12-06

На code HEAD `0a4b48b8c893690cb1ff7ecb4a64efabab251873` добавлена защита от ручного запуска watchdog service:

- `systemd_lease.py` задаёт для новой v7 service свойство `RefuseManualStart=yes`;
- независимая inspection проверяет это свойство при создании/сверке v7 lease и при подтверждении текущего watchdog invocation;
- legacy inspection/quiescence не требуют нового свойства по умолчанию, чтобы не ломать совместимость старых v5/v6 lease;
- live Ubuntu 24.04 integration test подтверждает, что прямой `systemctl start <service>` отклоняется. Timer-triggered activation остаётся допустимой.

Проверено на точном HEAD `0a4b48b8c893690cb1ff7ecb4a64efabab251873`:
- Validate standard #47579907941 — SUCCESS: 343 tests, 8 skipped; documentation validation, robustness benchmark и consumer-project suites SUCCESS.
- Windows finalization lock — SUCCESS.
- Linux sandbox probe #47579907952 — SUCCESS; privileged probes, включая ext4 image cleanup и systemd timer/service integration, SUCCESS.

**Открыто:** production watchdog expiry actor по-прежнему не реализован. Следующий шаг — связать timer-fire proof с durable `watchdog_expiry_intent`, candidate-scope quiescence и exact-generation ext4 unmount под одним `lifecycle_session` lock. Затем — штатный выход service и отдельная post-exit reconciliation. Quota остаётся выключенной.


## Production watchdog expiry actor — подтверждение актуального состояния (2026-12-06)

Запись выше «Watchdog timer-only activation guard» устарела как описание следующего этапа и должна читаться с учётом этого checkpoint. На code HEAD `45d2770d6fb58248632643453e39d7190a8534d1` реализован `scripts/watchdog_expiry.py` и внешний post-exit reconciler `scripts/watchdog_recovery.py`.

Подтверждено кодом и тестами:
- actor доказывает точный systemd timer/service invocation, PID и InvocationID;
- сохраняет durable `watchdog_expiry_intent` до cleanup, останавливает только timer;
- при наличии candidate identity quiesces и независимо проверяет exact candidate cgroup;
- размонтирует только последнюю записанную mount generation и сохраняет backing image/journal;
- завершает работу на `watchdog_lease_stop_intent`, не останавливая собственный service;
- внешний reconciler после выхода service независимо проверяет timer/service inactivity и отсутствие pending jobs, затем переводит журнал в `recovery_required`.

`tests/test_watchdog_expiry.py` покрывает порядок, arm race и отказные состояния. `tests/test_watchdog_expiry_live.py` выполняет privileged Ubuntu 24.04 integration с настоящими systemd timer/service, ext4 loop mount и candidate scope с detached descendant. Для actor checkpoint зафиксированы Linux probe #47627586169 и Validate standard #47627586163 — SUCCESS. На текущем PR HEAD `05889d750da61f3be4d2557086636434f8f945d7` оба workflow также завершились SUCCESS; последний commit изменял только этот статусный документ.

**Следующий незавершённый этап:** recovery после `recovery_required` уже имеет read-only inspection и отдельный remount actor; требуется объединить их с durable freeze/write-barrier, verified snapshot, unmount/detach и atomic restore/publish. Полная crash-injection matrix, generic runner prepare/finalize integration и quota rollout остаются открытыми. Workspace quota не включать.


## Recovery freeze and verified snapshot actor — implementation checkpoint (2026-12-06)

На code HEAD `9d606e4c29fcea2ea17db1d45e640e9ea5ad4711` реализован отдельный schema-v8 actor `scripts/recovery_freeze_snapshot.py`.

Подтверждено реализацией и тестами:
- actor принимает только `recovery_mounted` и retryable состояния `recovery_freeze_intent`, `recovery_frozen`, `recovery_snapshot_copying`;
- удерживает global workspace ownership lock, затем per-run lifecycle lock; manifest sidecar записывается через тот же pinned state-directory descriptor;
- повторно проверяет ownership, backing image, loop identity, watchdog quiescence, candidate scope, точный mount ID/namespace/target/ext4 source;
- выполняет `syncfs`, durable freeze intent и Linux FIFREEZE/FITHAW ioctl без shell-вызова `fsfreeze`;
- сохраняет исходный manifest в защищённый атомарный sidecar, создаёт snapshot только в отсутствующем sibling-пути, проверяет содержимое и сохраняет write-once `identity.snapshot`;
- retry принимает существующий snapshot только при наличии durable manifest и состоянии `recovery_snapshot_copying`; неполные, чужие и конфликтующие каталоги не перезаписываются и не удаляются;
- после успешного snapshot filesystem разморожена; loop остаётся подключённым, mount остаётся записанным в journal.

`tests/test_recovery_freeze_snapshot.py` проверяет порядок блокировок и операций, повтор после прерывания, complete/partial snapshot, отсутствие durable manifest и меж-run path collision. Привилегированный live test расширен: на Ubuntu 24.04 он проходит watchdog recovery, remount и реальный ext4 freeze → verified snapshot → thaw, после чего отдельно выполняет test-owned unmount/detach.

Проверки на точном code HEAD:
- Validate standard #47641637376 — SUCCESS: 408 tests, 10 skipped; документация, consumer-project tests и Windows finalization lock SUCCESS.
- Linux sandbox probe #47641637336 — SUCCESS; production recovery live test с реальными ext4/loop/systemd прошёл, остальные privileged probes также SUCCESS.

**Граница этапа:** это не production-ready recovery lifecycle. Полная crash-injection matrix по всем границам freeze/manifest/copy/thaw ещё не завершена. Отдельные actors для recovery unmount/detach, atomic workspace displacement/publication и restored-tree verification не реализованы. Generic runner integration и workspace quota не включены.

Следующий шаг: завершить adversarial crash/retry matrix для freeze/snapshot actor, затем реализовать отдельный exact-generation recovery unmount/detach actor. Не объединять PR и не включать quotas.
