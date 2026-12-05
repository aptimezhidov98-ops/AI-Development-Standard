# PROJECT STATUS — актуальная контрольная точка

**Дата:** 2026-12-05  
**Назначение:** короткая рабочая сводка для ИИ и владельца. Исторические записи сохранены без сокращения в [архиве](docs/archive/PROJECT_STATUS_HISTORY.md). Не загружайте архив при каждом продолжении — открывайте только при необходимости проверить старое решение.

## Источник истины

- Репозиторий: [AI-Development-Standard](https://github.com/aptimezhidov98-ops/AI-Development-Standard)
- Рабочая ветка: `feat/linux-bwrap-runner-integration`
- PR: [#13 — Draft, open](https://github.com/aptimezhidov98-ops/AI-Development-Standard/pull/13)
- Проверенный HEAD: `bb8bb34207c7b32dd903dda32d5d02672f5eca88`
- `main` на момент проверки: `be1a64777b1b85d1520908ff04589e49f7b5df49`
- PR #13 направлен в `main`; основная ветка не изменялась.
- На точном HEAD `bb8bb34207c7b32dd903dda32d5d02672f5eca88` все три запуска GitHub Actions завершились SUCCESS:
  - Validate standard (PR): [47543410636](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/47543410636)
  - Linux sandbox probe (PR): [47543410566](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/47543410566)
  - Linux sandbox probe (push): [47543403122](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/47543403122)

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
- Sandbox backend и process containment primitives: `scripts/sandbox_backend.py`, `scripts/process_scope.py`.
- Systemd lease inspection/quiescence: `scripts/systemd_lease.py`.
- Ext4 image, journal, loop/mount primitives: `scripts/ext4_workspace_helper.py`.
- Candidate scope identity helper: `scripts/candidate_scope.py`.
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

## Аудит и инструменты

- Историческая контрольная точка до этого краткого формата: [PROJECT_STATUS_HISTORY.md](docs/archive/PROJECT_STATUS_HISTORY.md).
- Graphify подключён к инструментам, но на момент аудита его API сообщает, что в workspace нет репозиториев, разрешённых для agent analysis (`needs_github`). Поэтому граф зависимостей пока не проверен. Для Graphify нужно установить GitHub App на аккаунт владельца репозитория и включить этот репозиторий в Graphify → Repositories, затем дождаться индексации.
- Предварительно выявленный источник лишней нагрузки на контекст — прежний длинный журнал контрольных точек. История сохранена, но теперь не должна читаться целиком при каждом продолжении. Размер исходного журнала был около 88 тыс. символов; краткая сводка заменяет его в корневом файле.

## Правило продолжения

Сначала сверить реальный GitHub state и найти первый незавершённый пункт выше. Не повторять уже подтверждённые этапы без нового основания. Кратко сообщать: подтверждено / осталось / следующий шаг.