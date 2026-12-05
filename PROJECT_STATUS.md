# PROJECT STATUS — актуальная контрольная точка

**Дата:** 2026-12-05  
**Назначение:** короткая рабочая сводка для ИИ и владельца. Исторические записи сохранены без сокращения в [архиве](docs/archive/PROJECT_STATUS_HISTORY.md). Не загружайте архив при каждом продолжении — открывайте только при необходимости проверить старое решение.

## Источник истины

- Репозиторий: [AI-Development-Standard](https://github.com/aptimezhidov98-ops/AI-Development-Standard)
- Рабочая ветка: `feat/linux-bwrap-runner-integration`
- PR: [#13 — Draft, open](https://github.com/aptimezhidov98-ops/AI-Development-Standard/pull/13)
- Последний проверенный code HEAD: `712bf5e507738fdbb102068d60777af63aaedeb7`
- `main` на момент проверки: `be1a64777b1b85d1520908ff04589e49f7b5df49`
- PR #13 направлен в `main`; остаётся Draft/open. Основная ветка не изменялась.
- На точном code HEAD `712bf5e507738fdbb102068d60777af63aaedeb7` все PR-проверки завершились SUCCESS:
  - Linux sandbox probe (PR): [47565817604](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/47565817604)
  - Validate standard (PR): [47565817602](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/47565817602)
  - Windows finalization lock — SUCCESS в составе Validate standard.
- На предыдущем HEAD `5f1ed4357657b2398a83a9c785e91d50953a4679` также успешно прошли Linux sandbox probe, Validate standard и Windows finalization lock.

Перед каждым новым этапом заново сверяйте branch, PR, HEAD, изменённые файлы и CI. Эти SHA и статусы — контрольная точка, а не замена новой проверке.

## Цель и неизменяемые ограничения

Проект создаёт универсальный стандарт разработки ПО с ИИ: инструкции, адаптеры клиентов, профили, установщик, benchmark/evidence pipeline, sandbox и lifecycle управления недоверенным кодом.

- Не ослаблять защитные проверки, тесты и fail-closed поведение ради сокращения кода или ускорения CI.
- Не удалять исторические доказательства и решения без подтверждённой причины.
- Не выполнять merge, release, deploy и изменения `main` без отдельного разрешения владельца.
- Не объявлять компонент готовым на основании документации или unit-тестов, если live integration и соответствующая проверка не выполнены.
- Workspace quota, end-to-end recovery и production readiness не считать реализованными.

## Подтверждённая реализация

- Универсальный runner: `scripts/agent_benchmark_generic.py`.
- `scripts/agent_benchmark_generic.py` содержит действующий Linux Bubblewrap launcher; `scripts/sandbox_backend.py` пока только типизированный контракт и fake для тестов, не production backend.
- `scripts/process_scope.py` — read-only cgroup-v2 observer для проверенной systemd service scope; он ещё не подключён к candidate lifecycle actor/quiescer.
- Systemd lease inspection/quiescence: `scripts/systemd_lease.py`.
- Ext4 image, journal, loop/mount primitives: `scripts/ext4_workspace_helper.py`.
- Candidate scope identity helper: `scripts/candidate_scope.py`; он уже используется при проверке candidate identity в journal schema v6.
- `scripts/workspace_snapshot.py` реализует проверенные inventory/snapshot primitives из первого задания lifecycle plan, но пока не подключён к finalizer/watchdog/recovery. Это не означает, что snapshot/restore lifecycle реализован.
- Schema v6 candidate lifecycle journal реализован в `scripts/ext4_workspace_helper.py`; строгая schema v5 сохранена отдельно, автоматической миграции v5 → v6 нет.
- Контракты: [candidate execution](docs/benchmark-runs/CANDIDATE-AGENT-EXECUTION-CONTRACT.md), [schema v6](docs/benchmark-runs/CANDIDATE-JOURNAL-SCHEMA-V6.md), [ext4 recovery](docs/benchmark-runs/EXT4-WORKSPACE-RECOVERY-CONTRACT.md).
- Детальный план: [ext4 workspace lifecycle plan](docs/superpowers/plans/2026-12-05-ext4-workspace-quota.md).

## Открытые задачи — не считать выполненными

1. Реализовать отдельный candidate-scope observer/quiescer: exact systemd unit identity, ControlGroup, cgroup-v2 population, pending jobs, unload/race handling и fail-closed поведение.
2. Создать controller-owned adapter, запускающий внешний CLI-агент в точной candidate scope. Не смешивать её с transient scope baseline/final acceptance команд generic runner.
3. Подключить observer и adapter к schema-v6 journal и watchdog; проверить launch/stop races и detached descendants.
4. Реализовать recovery actor и полную crash-injection matrix. До подтверждения quiescence запрещено размонтировать workspace.
5. Отдельно решить workspace quota. Она сейчас вне текущего этапа и не должна незаметно добавляться в candidate lifecycle work.

Следующий этап: candidate-scope observer/quiescer с TDD и live systemd integration. После изменений — diff, целевые тесты, полный CI на точном новом HEAD и обновление этой контрольной точки.

## CI и оптимизация — 2026-12-05

В рабочей ветке выполнены три точечных изменения CI:
1. Удалён отдельный push-триггер Linux sandbox probe: на PR этот же специализированный workflow выполняется один раз, без дублирующего push-запуска.
2. Полный набор repository unit tests в Linux sandbox workflow запускается только при ручном `workflow_dispatch`; для каждого PR полный набор уже выполняет `Validate standard`. Специализированные Linux/live probes сохранены.
3. `PROJECT_STATUS.md` исключён из path filter Linux sandbox probe. Это предотвращает запуск probe в будущих PR, где меняется только контрольная документация. В текущем PR #13 Linux workflow всё ещё запускается при новых commits, поскольку совокупный diff самого PR уже содержит sandbox-файлы, совпадающие с path filter. `Validate standard` остаётся обязательной проверкой.
4. В привилегированном Linux workflow повторный запуск всех mocked/unit-тестов ext4 и systemd заменён запуском только трёх live integration tests: двух `real_loop` и одного `real_systemd`. Полный набор этих unit-тестов по-прежнему запускается в `Validate standard`.

Изменения проверены на указанном выше точном code/workflow HEAD и CI runs. На этом HEAD live-проверки прошли: ext4 — 2/2, systemd — 1/1; основной набор тестов и Windows finalization lock также прошли. Защитные проверки и сами тесты не удалялись.

Текущий приоритет — завершить аудит/оптимизацию репозитория без параллельного начала следующего этапа schema-v6 разработки. Graphify в рабочий процесс не включать.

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
- Аудит не завершён: остаётся проверить оставшиеся cross-module call sites и точечные потенциальные дубли в тестах/документации. Код, тесты, fixtures и исторические доказательства в ходе этого аудита не удалялись.

## Правило продолжения

Сначала сверить реальный GitHub state и найти первый незавершённый пункт выше. Не повторять уже подтверждённые этапы без нового основания. Кратко сообщать: подтверждено / осталось / следующий шаг.
