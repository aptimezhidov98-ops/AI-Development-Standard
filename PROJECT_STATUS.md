# PROJECT STATUS — актуальная контрольная точка

**Дата:** 2026-12-06  
**Назначение:** короткая рабочая сводка для ИИ и владельца. Исторические записи сохранены без сокращения в [архиве](docs/archive/PROJECT_STATUS_HISTORY.md). Не загружайте архив при каждом продолжении — открывайте только при необходимости проверить старое решение.

## Источник истины

- Репозиторий: [AI-Development-Standard](https://github.com/aptimezhidov98-ops/AI-Development-Standard)
- Рабочая ветка: `feat/linux-bwrap-runner-integration`
- PR: [#13 — Draft, open](https://github.com/aptimezhidov98-ops/AI-Development-Standard/pull/13)
- Последний проверенный code HEAD: `3bd34af3c0b0ffa7969dd2855623734ac0b811ac`.
- На точном HEAD `3bd34af3c0b0ffa7969dd2855623734ac0b811ac` обе PR-проверки завершились SUCCESS: [Validate standard #47576496262](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/47576496262) и [Linux sandbox probe #47576496263](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/47576496263). Validate standard: 325 tests, 7 skipped; Windows finalization lock SUCCESS. Linux live probes, включая ext4, systemd lease inspection/quiescence и candidate scope containment/quiescence, SUCCESS.
- `main` на момент проверки: `be1a64777b1b85d1520908ff04589e49f7b5df49`
- PR #13 направлен в `main`; остаётся Draft/open. Основная ветка не изменялась.
- На точном code HEAD `52e75e1779cb6fb2451ab0e64b6f15465beed6ef` все PR-проверки завершились SUCCESS:
  - Linux sandbox probe (PR): [47568796608](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/47568796608)
  - Validate standard (PR): [47568796568](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/47568796568)
  - Validate standard: 287 тестов, 7 пропущены; Windows finalization lock — SUCCESS.
  - Privileged live candidate-scope probe: detached descendant remained in the exact cgroup after parent exit; exact scope stop and empty-cgroup verification passed.
- На последнем HEAD ветки `4f89bc8ffd40fd0423c4e051796a3b3c068d71f9` после добавления adapter protocol документации повторно прошли обе проверки: [Validate standard #47570056964](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/47570056964) и [Linux sandbox probe #47570056965](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/47570056965). В Validate standard прошли компиляция, проверка структуры документации, полный набор тестов проекта, consumer acceptance/unit tests и Windows finalization lock. Linux live probes, включая candidate-scope containment/quiescence, завершились SUCCESS; отдельный полный unit-test шаг в Linux workflow штатно пропущен, поскольку он уже выполняется в Validate standard.
- На предыдущем HEAD `5f1ed4357657b2398a83a9c785e91d50953a4679` также успешно прошли Linux sandbox probe, Validate standard и Windows finalization lock.

Перед каждым новым этапом заново сверяйте branch, PR, HEAD, изменённые файлы и CI. Эти SHA и статусы — контрольная точка, а не замена новой проверке.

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

1. Candidate-scope observer/quiescer и journal-locked actors для launch intent, start verification и stop verification реализованы; остаётся связать их с реальным CLI process supervisor и ext4 watchdog/recovery actors.
2. Создать controller-owned adapter/launcher, запускающий внешний CLI-агент в точной candidate scope. Не смешивать её с transient scope baseline/final acceptance команд generic runner.
3. Реализовать systemd lease-arm actor по schema v7: durable intent → создание точной timer/service pair → независимый readback → lease_armed; проверить crash/retry/collision cases.

4. Реализовать recovery actor и полную crash-injection matrix. До подтверждения quiescence запрещено размонтировать workspace.
5. Отдельно решить workspace quota. Она сейчас вне текущего этапа и не должна незаметно добавляться в candidate lifecycle work.

Следующий этап: реализовать journal-locked systemd lease-arm actor для schema v7 и его crash-reconciliation tests. Затем связать candidate stop, watchdog и ext4 recovery под одним per-run lock. Реальный CLI launcher, credential isolation и tool/network boundary остаются отдельными будущими этапами.

## Controller-owned adapter protocol — 2026-12-06

Добавлен `docs/benchmark-runs/AGENT-ADAPTER-PROTOCOL.md`. Документ фиксирует trust domains, vendor-neutral adapter contract, credential broker/proxy gate, раздельную сетевую границу агента и shell/tool processes, workspace isolation, lifecycle ordering и критерии допуска CLI.

Конкретный CLI пока не выбран. Ни один агент не запускается; API credentials, network egress, shell execution boundary, реальный launcher и watchdog/recovery wiring не реализованы. Journal-backed candidate lifecycle actors готовы, но сами по себе не запускают агент. Не обходить эти gates передачей ключа в environment или ослаблением существующего Bubblewrap runner.

## Schema v7 lease-arm intent — 2026-12-06

На точном HEAD `3bd34af3c0b0ffa7969dd2855623734ac0b811ac` реализована новая строгая схема журнала:
- `mounted → lease_arm_intent → lease_armed`; прямой переход `mounted → lease_armed` в v7 запрещён.
- Точная timer/service identity сохраняется до внешнего systemd side effect.
- Разрешён watchdog expiry из lease-arm intent для обработки гонки с запуском таймера.
- Схемы v5/v6 сохранены без автоматической миграции; candidate lifecycle actors принимают v6/v7.
- Проверки: 325 tests, 7 skipped; Validate standard SUCCESS, Windows finalization lock SUCCESS, Linux sandbox/live probes SUCCESS.

Реальное создание timer/service pair, runtime confirmation actor, watchdog/recovery actor и полный crash-injection matrix ещё не реализованы. Сама schema v7 фиксирует безопасный порядок записи, но не выполняет systemd операции.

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
