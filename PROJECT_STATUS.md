# PROJECT STATUS — актуальная контрольная точка

## Gate E остаётся открытым · 16.12.2026 после PR #34

- [main после PR #34](https://github.com/aptimezhidov98-ops/AI-Development-Standard/commit/2d8d6b3dace48ce92f3a7e92e82e9a101333bf1d) прошёл [обычный CI](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/49890458862).
- [Проверка Gate E](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/49890860786) подтвердила отключённые квоты. Helper сообщил complete. Чтение восстановленного файла 0600 от имени исходного пользователя завершилось PermissionError. Итоговые проверки отсутствия монтирования и образа не выполнены.
- Предложено сохранять и проверять владельца файлов и каталогов при штатном снимке. Проверка на runner дополнительно требует совпадения UID, GID и режима файла. После ревью и разрешённого слияния нужны CI нового main и отдельное разрешение на Gate E. Gate F и постоянные квоты заблокированы.

### История после PR #32

- На [main после PR #32](https://github.com/aptimezhidov98-ops/AI-Development-Standard/commit/f082cdf250e07c4286d9d57f62f0d5cfad48f7ea) прошёл [обычный CI](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/49888113930). Изменения диагностики #31 уже включены в #32.
- [Привилегированная проверка](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/49889445215) подтвердила подготовку ext4 и отключённые квоты. Сбой на `normal_finalization_snapshot_verify_workspace_ownership` произошёл до проверки UID смонтированного каталога. Эта проверка и последующие стадии ещё не подтверждены на runner.
- Воспроизведено попадание записи запуска в два списка журналов. Предлагаемое исправление отделяет новые файлы запуска расширением `.intent`. Старые записи не удаляются. [Правила совместимости](docs/benchmark-runs/PRIVILEGED-WORKSPACE-HELPER-INSTALL.md).
- Дальше нужны ревью, отдельное разрешение на слияние, полный CI нового main и разрешение на новую привилегированную проверку того же SHA. Предыдущее разрешение использовано. Gate F и постоянные квоты остаются заблокированы.

### История до слияния PR #32

- База проверки [main после PR #30](https://github.com/aptimezhidov98-ops/AI-Development-Standard/commit/f5ccf910be1c795b348eef6d0a42264a26797b81). [Обычный CI](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/48964165621) прошёл. [Отдельный запуск Gate E](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/48965298399) остановился в `normal_finalization_snapshot_actor`. Точный внутренний шаг этот запуск не записал.
- [PR #31](https://github.com/aptimezhidov98-ops/AI-Development-Standard/pull/31) добавил диагностику. [CI](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/49171148041) подтверждает только его HEAD `708b82626c4ef284ec7435f5c05ac1576a5b4e66`.
- В предлагаемом исправлении проверка корня смонтированного workspace при штатном снимке и размонтировании соответствует владельцу и режиму из prepare. UID берётся после проверки живого launcher и доверенной записи запуска. Автономное восстановление после аварии требует отдельной проверки. Очистка дескрипторов сохраняет исходный этап ошибки.
- Сверить текущие GitHub HEAD и CI перед продолжением. Следующий шаг после ревью и разрешённого слияния — полный CI нового main, затем отдельно согласованный privileged Gate E acceptance на том же SHA. Gate F и постоянные квоты остаются заблокированы.

## История до PR #28

### Gate E на момент PR #27

- Репозиторий: `aptimezhidov98-ops/AI-Development-Standard`.
- `main` base HEAD: `b1b2756d1e0c29bc1633e85079c5df1de7ae758a`.
- PR #27: Draft/open, не merged; ветка `feat/gate-e-normal-finalization`.
- Последний проверенный PR HEAD: `73b636a96487c368deaa2871441e94ce1e5b8efc`.
- Required CI run `48793953822` (#1571): **SUCCESS** на том же точном HEAD; Linux validation и Windows finalization-lock jobs завершились успешно.
- Security review выявил и исправил ошибку rollback: при `O_EXCL`-отказе повторное создание launch intent могло удалить уже существовавший one-way intent. Теперь удаляется только inode, созданный текущим вызовом; duplicate-create regression test проверяет сохранность точных байтов существующего файла.
- Устранён 30-секундный предел для trusted `finalize` helper request: snapshot/restore большого ext4 image может занимать существенно дольше коротких `inspect`/intent операций. Для lifecycle handoff задан отдельный 6-часовой timeout; добавлен regression test, проверяющий точный предел.
- Watchdog при остановке недоверенного finalizer scope сначала посылает `SIGKILL` всем процессам только в точном run-bound scope, затем останавливает unit и независимо подтверждает пустое состояние; тест фиксирует порядок `kill` → `stop`.
- В coordinator исправлен re-entry после durable `lease_stopped` при отсутствии candidate. Regression tests моделируют прерывание coordinator после lease stop и каждого normal actor commit (snapshot, unmount, restore, cleanup); повторный вызов проверяет пропуск уже зафиксированных стадий. Настоящие abrupt process-crash сценарии проверяются отдельной fork-based watchdog recovery suite.
- Обычный CI зелёный, но полный diff/security sign-off и privileged Gate E acceptance ещё не завершены; Gate E остаётся незакрытым.
- PR содержит 23 изменённых файла: Generic Runner, trusted helper/protocol, finalizer scope/launch intent, normal finalization coordinator, watchdog/recovery, packaging и regression tests.
- Generic Runner ext4 finalization интегрирован с root-owned helper и state-driven coordinator. Acceptance выполняется в детерминированном run-bound scope; FINALIZING и launch intent предотвращают повторный запуск; неоднозначный результат блокирует HARNESS_PASS; prepared evidence перепроверяется после acceptance; terminal evidence допускается только после подтверждённого lifecycle complete.
- Документация установки helper обновлена под расширенный protocol v1: `finalizer_intent` и `finalize`, их точные границы и fail-closed поведение больше не противоречат коду.
- Проведён focused security review ключевых путей Generic Runner, helper/protocol, coordinator, watchdog и finalizer scope/launch-intent. Полный diff sign-off и privileged acceptance handoff ещё не завершены; Gate E пока **не объявляется завершённым**.
- Privileged live acceptance не запускался; PR не объединялся; persistent ext4 quotas не включались; shipped profiles не менялись.
- Следующий шаг: завершить полный diff/security review, затем подготовить privileged acceptance workflow и запросить отдельное разрешение владельца до его запуска.

## Подтверждённые завершённые этапы

### Gate A — привилегированная граница

- PR #14 закрепил точную sudoers-команду для isolated Python invocation и фиксированного root-owned helper.
- Helper устанавливается из root-owned пакета; произвольные команды, произвольные пути и пользовательский checkout как root не допускаются.
- Протокол v1 ограничен операциями `prepare` и read-only `inspect`; произвольный cleanup/finalize API не добавлялся.

### Gate B — доступ к ext4 workspace

- Gate B run `48336007703` подтвердил установку пакета, ограниченный sudo-вызов, реальную подготовку ext4 workspace, независимую проверку mount/watchdog, доступ candidate UID/GID 65534 к workspace и отказ в посторонней root-команде.
- Все 21 шага успешны. Постоянные ext4 quotas не включались.

### Gate C — конфигурационный контракт Generic Runner

- PR #16 merged.
- `sandbox.workspace_image_bytes` и `sandbox.workspace_inode_limit` принимаются только вместе; оба значения — exact integers (bool отклоняется).
- Диапазоны: image 16 MiB–16 GiB, inode limit 128–1,000,000; требуется `sandbox.mode: required` на Linux.
- Если ключи отсутствуют, существующее поведение Generic Runner не меняется.
- В shipped profiles ext4-настройки не добавлены. Inode limit задаёт число inode при форматировании; это не user/project quota.

### Gate D — интеграция Generic Runner prepare (PR #17 и acceptance fix PR #26) — завершено

- PR #17 объединён в `main`; Generic Runner использует установленный root-owned helper через фиксированную sudo-команду. Checkout-код не запускается от root.
- Workspace path ограничен canonical child `/var/lib/ai-development-standard/workspaces/<run_id>`; controller/helper обеспечивают запрет повторного и конкурентного prepare для одного run ID.
- Runner проверяет schema-v8, `lease_armed`, mount generation 1, ext4 identity, watchdog, journaled parent device/inode и mount-root device/inode. Проверки повторяются после fixture copy и baseline; redacted `workspace_ext4` включён в prepared evidence, run token не раскрывается.
- При неоднозначном результате helper invocation workspace и journal сохраняются; runner удаляет только собственные artifacts и не выполняет ext4 unmount/detach/recursive cleanup.
- PR #26 исправил только acceptance evidence assertion: он больше не требует `workspace_ext4.prepare_reused` в read-only inspect response; защита от повторного prepare сохранена в helper response validation.
- PR #26 объединён; merge commit / Gate D base HEAD: `b1b2756d1e0c29bc1633e85079c5df1de7ae758a`.
- Required Validate standard run `48747333117`: **SUCCESS** на точном main HEAD. Manual Gate D acceptance run `48752452706`: **SUCCESS** на том же HEAD.
- Gate D подтверждён завершённым. Gate E normal finalization/recovery и Gate F остаются отдельными этапами.
- Persistent ext4 quotas не включались; shipped profiles не менялись.

## Незавершённое и следующий шаг

1. PR #27 (Gate E) остаётся Draft/open и не объединён. Базовый `main` HEAD — `b1b2756d1e0c29bc1633e85079c5df1de7ae758a`.
2. Обычный CI на implementation HEAD `301a4e874591f8992ab01489340cc6ea53b71313` прошёл (run `48788132818`, #1533). Privileged Gate E acceptance не запускался.
3. Завершить оставшийся полный diff/security review PR #27, проверить все coordinator hand-off/re-entry границы и синхронизировать документацию с итогом.
4. Подготовить privileged Gate E acceptance workflow, но не запускать его до отдельного явного разрешения владельца.
5. После успешной acceptance отдельно запросить разрешение на перевод PR из Draft/merge; после merge проверить полный CI на новом `main` HEAD и продолжить Gate F.

## Постоянные ограничения

- Не запускать privileged workflow из PR-controlled кода; только вручную на `main` с явным owner confirmation.
- Не включать постоянные ext4 quotas и не добавлять ext4-настройки в shipped profiles без отдельного разрешения владельца после полного lifecycle acceptance.
- Не запускать runner или candidate без обязательной изоляции там, где профиль требует sandbox.
- До выпуска заменить зарезервированный `.invalid` maintainer contact в Debian package metadata.

## Normal finalization unmount/detach — completed checkpoint (2026-12-08)

- `scripts/recovery_unmount_detach.py` принимает normal schema-v8 `snapshot_verified` только при единственной initial mount generation 1; recovery route и его state graph сохранены.
- До destructive действий проверяются exact workspace/image/loop/snapshot/manifest identity, snapshot contents, отсутствие reservation, точная stopped watchdog lease и quiescent candidate scope. После durable `unmount_intent` выполняется exact unmount и namespace mount-absence verification; затем записывается `loop_detach_intent`, выполняется detach закреплённого loop descriptor и независимая проверка unbound device. Повтор после `loop_detach_intent` только доказывает detach и никогда не повторяет `LOOP_CLR_FD` при неоднозначности.
- `tests/test_recovery_unmount_detach.py` покрывает normal generation-1 success/retry, отказ на recovery mount history, повреждённый/усечённый snapshot, неверные loop/mount/lease и конкурирующий actor. `tests/test_recovery_unmount_detach_process_crash.py` повторяет четыре реальные `fork` process-death границы и для normal finalization, и для recovery: до unmount side effect, после unmount side effect, до detach side effect и после detach side effect.
- Validate standard `48069933462`: **SUCCESS** на HEAD `59734ea63b56b4ab7207aba3f43d78c24c3283c8`; полный repository unit suite и остальные проверки workflow прошли. Linux sandbox probe `48069933748`: **SUCCESS** на том же HEAD; privileged/live probes прошли.
- PR #13 открыт, Draft, не смержен; base `main` не изменялась. Workspace quotas выключены.

## Normal finalization restore/publication — completed checkpoint (2026-12-08)

- `scripts/recovery_restore_publish.py::restore_and_publish_recovery_workspace()` теперь явно поддерживает обе траектории: normal finalization с единственной immutable mount generation 1 и recovery с append-only multi-generation history. Существующий durable state graph `loop_detached → restore_displace_intent → workspace_displaced → restore_publish_intent → workspace_restored` сохранён.
- Перед публикацией actor сверяет exact run-bound snapshot path, no-follow directory identity, parent device, snapshot device/inode, durable source manifest и содержимое snapshot. Проверяются workspace/image/loop identity, отсутствие mount, detached loop, stopped watchdog lease и quiescent candidate scope. Original empty mountpoint перемещается через `renameat2(RENAME_NOREPLACE)`; snapshot публикуется отдельным intent-first rename. После публикации restored tree повторно сверяется с manifest. Backing image и displaced directory сохраняются для отдельного cleanup actor.
- Retry корректно различает snapshot на исходном sibling path и уже опубликованный snapshot в workspace path. После crash между каждым durable intent/rename операция сверяет точные inode identities и не перезаписывает существующие пути.
- `tests/test_recovery_restore_publish_process_crash.py` теперь запускает все четыре реальные `fork` process-death/re-entry границы как для recovery, так и для normal generation 1: до/после displacement rename и до/после publication rename. `tests/test_recovery_restore_publish.py` сохраняет regression для fsync failure, ambiguous paths, snapshot mismatch, active lease/candidate и idempotent terminal retry.
- На точном HEAD `9e62fdac8cc9c36858d26f2743ebff4a1059f31b`: Validate standard run `48084769678` **SUCCESS** — 642 repository tests, 14 skipped; Linux sandbox probe run `48084769665` **SUCCESS** — все 22 privileged/live steps прошли.
- PR #13 остаётся Draft и не объединён; `main` не менялась. Workspace quotas выключены.

**Next step:** normal lifecycle support in `scripts/recovery_cleanup.py`, including initial mount-namespace witness validation and last-in-order removal, with focused and process-crash/re-entry tests.


## Normal cleanup process-crash/re-entry — completed checkpoint (2026-12-08)

- Code commit: `6dd75dc3d5ea8069d8e9cc75af37ba3343014507` (`test: cover normal cleanup process crash recovery`). Production cleanup actor не менялся: проверка подтвердила, что `scripts/recovery_cleanup.py` уже принимает normal schema-v8 состояния и выполняет требуемые identity/mount/lease/witness guards.
- `tests/test_recovery_cleanup_process_crash.py` теперь запускает существующую реальную process-death/re-entry матрицу также для normal finalization: fixture использует только immutable mount generation 1; recovery fixture сохраняет multi-generation history. Новый наследник повторяет все crash-boundary tests без дублирования test logic.
- Validate standard run `48098635961`: **SUCCESS** на точном HEAD; все шаги документации, compile, benchmark/consumer acceptance и unit tests, а также Windows fail-closed checks успешны.
- Linux sandbox probe run `48098635642`: **SUCCESS** на том же HEAD; все активные live probes успешны. Отдельный repository-unit-test step в PR event штатно skipped; полный suite выполняется Validate standard.
- PR #13 открыт, Draft, 155 changed files; `main` не менялась. Workspace quotas выключены; merge/release/deploy не выполнялись.

**Следующий этап:** проверить и интегрировать ext4 workspace lifecycle в Generic runner `prepare` (опциональные `sandbox.workspace_image_bytes` и `workspace_inode_limit`), но сначала выполнить contract/dependency review всего prepare→handoff→finalize path. Mount должен быть готов до fixture copy, watchdog lease — подтверждён до PREPARED; все ambiguous states остаются fail-closed. Не включать настройки в shipped profiles и не включать quotas без отдельного разрешения владельца.

## Источник истины

- PR: https://github.com/aptimezhidov98-ops/AI-Development-Standard/pull/13
- Branch: `feat/linux-bwrap-runner-integration`
- Verified code HEAD: `524d1dcbfdafb38e2a77400a07960711da3abd57`
- Validate standard run `48067152858` — SUCCESS (631 tests, 14 skipped).
- Linux sandbox probe run `48067152797` — SUCCESS.

Перед каждым новым этапом заново сверяйте branch, PR, HEAD, changed files и CI. Нижняя историческая часть документа не заменяет актуальную контрольную точку.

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
- `scripts/workspace_snapshot.py` используется recovery freeze/snapshot actor для durable manifest, создания и проверки snapshot. Отдельный recovery cleanup actor удаляет manifest после успешного восстановления; normal runner finalizer wiring и generic runner integration пока отсутствуют.
- Schema v5, v6 и v7 journal formats валидируются отдельно; schema v7 добавляет durable `lease_arm_intent` и требует записи точной lease identity до systemd side effect. Автоматической миграции нет.
- Контракты: [candidate execution](docs/benchmark-runs/CANDIDATE-AGENT-EXECUTION-CONTRACT.md), [agent adapter protocol](docs/benchmark-runs/AGENT-ADAPTER-PROTOCOL.md), [schema v6](docs/benchmark-runs/CANDIDATE-JOURNAL-SCHEMA-V6.md), [schema v7](docs/benchmark-runs/CANDIDATE-JOURNAL-SCHEMA-V7.md), [ext4 recovery](docs/benchmark-runs/EXT4-WORKSPACE-RECOVERY-CONTRACT.md).
- Детальный план: [ext4 workspace lifecycle plan](docs/superpowers/plans/2026-12-05-ext4-workspace-quota.md).

## Открытые задачи — не считать выполненными

1. Реализовать fail-closed reconciliation прерванной начальной подготовки. Нельзя автоматически принимать или удалять image после crash в image_create_intent без durable inode identity; loop/mount/systemd side effects требуют независимой проверки перед продолжением.
2. Закрыть оставшиеся lifecycle crash/race cases: service-exit/reconciliation, loop reuse/duplicate attachment, mount-generation replacement, disk-full/inode exhaustion, snapshot corruption/truncation и concurrent actors.
3. Реализовать отдельный controller/orchestrator, координирующий prepare → candidate handoff → watchdog/finalize → recovery → restore → cleanup, сохраняя trust boundaries и intent-first ordering.
4. Реальный candidate CLI launcher, process supervision, credential broker, egress proxy и tool-process isolation остаются отдельными задачами. Не передавать секреты через argv/environment и не обходить Bubblewrap isolation.
5. Отдельно оценить seccomp и дополнительные kernel trust-boundary gates. Generic runner не должен получать прямую ext4 lifecycle wiring. Workspace quota остаётся выключенной до полного прохождения обязательной матрицы и отдельного разрешения владельца.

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


## Initial ext4 image-creation recovery boundary — 2026-12-06

На PR code HEAD `f618a425c9fec122746a7a5d0a0a95e48096fe50` добавлено безопасное продолжение первоначальной подготовки после process interruption на границе `image_create_intent`.

Подтверждено:
- если журнал уже существует в `image_create_intent`, image path отсутствует, workspace identity и image-parent identity совпадают с durable journal, а ownership inventory не выявляет конфликтов — `resume_initial_image_creation()` создаёт образ и записывает его точные device/inode/size в переход `image_created`;
- контроллер распознаёт уже существующий initial journal и вызывает этот recovery path вместо повторного создания журнала;
- если файл образа существует, но его inode ещё не записан в журнал, recovery отказывает fail-closed. Файл сохраняется без чтения содержимого, принятия его за свой, удаления или перезаписи;
- изменение image-parent identity блокирует recovery;
- блокировки берутся в установленном порядке: global workspace ownership lock, затем per-run lifecycle lock.

Добавлены пять проверок, включая POSIX process-death сценарии:
- авария до выделения образа — безопасный повтор проходит;
- авария после создания образа, но до durable identity transition — повтор блокируется и сохраняет неоднозначный файл;
- чужой/непривязанный файл и заменённый родительский каталог не изменяются.

Проверки на точном HEAD:
- Validate standard #47655704958 — SUCCESS: 483 tests, 10 skipped; документация, consumer-project suites и Windows finalization locking SUCCESS.
- Linux sandbox probe #47655704923 — SUCCESS; все privileged probes прошли, включая production ext4 workspace controller, systemd watchdog cleanup и tmpfs scope.
- PR #13 остаётся open/Draft; base `main` не менялась. Workspace quota не включать.

**Граница этапа:** это recovery только для начальной границы создания образа. Существующий образ без записанной inode identity намеренно остаётся неоднозначным и требует отдельного безопасного решения; автоматическое adoption/deletion запрещено. Повторное продолжение более поздних initial states (`image_created`, `filesystem_format_intent`, `loop_attach_intent`, `mount_intent`, `lease_arm_intent`) ещё не реализовано и должно разбираться отдельно с проверкой соответствующего kernel/systemd side effect.

Следующий шаг: спроектировать и протестировать восстановление из `filesystem_format_intent` и `loop_attach_intent`, особенно поиск и доказательство exact backing-image loop binding после аварии до записи loop identity. Не выделять новый loop device, пока прежний не исключён или не подтверждён.


## Initial ext4 filesystem-format recovery boundary — 2026-12-07

На PR code HEAD `7c49c57a8414e70cced92387fed79e0b4e64e999` подтверждён recovery после реального успешного `mkfs.ext4`, когда процесс завершился до durable journal transition.

Подтверждено privileged live-тестами `tests/test_ext4_workspace_controller_live.py`:
- `test_recovers_real_ext4_format_after_process_death_before_journal_write`: дочерний процесс выполнил реальный `mkfs.ext4` и завершился до записи `filesystem_formatted`; recovery распознал существующую ext4 filesystem, продвинул journal из `filesystem_format_intent` и не вызвал повторное форматирование.
- `test_invalid_real_ext4_format_intent_fails_closed_without_reformatting`: невалидный/неформатированный образ не был принят; recovery отказал fail-closed, не вызвал `format_image`, сохранил image identity и исходный journal.
- Весь live-набор production ext4 workspace controller: 5 tests, 63.388 seconds, SUCCESS.

Проверки на точном HEAD:
- Validate standard run `47835182508` — SUCCESS; документационная валидация, installer/benchmark assets, consumer-project acceptance/unit tests и Windows finalization checks SUCCESS.
- Linux sandbox probe run `47835182358` — SUCCESS; production ext4 workspace controller live step SUCCESS. Полный общий unit-test suite в Linux workflow штатно пропущен; live-набор контроллера был отдельно выполнен и завершился SUCCESS.
- PR #13 остаётся open/Draft, base `main`; 152 изменённых файла. Merge не выполнялся.

**Граница этапа:** восстановление после подтверждённого завершения `mkfs.ext4` покрыто. Следующая незавершённая граница — безопасное восстановление после фактического loop attachment до durable journal transition (`loop_attach_intent`); ранее добавленные live-тесты этой границы должны оставаться регрессионной защитой. После неё требуется отдельно проверять mount-intent recovery и последующие initial states. Workspace quota остаётся выключенной.


## Mount-intent recovery live verification and CI retry — 2026-12-08

На code HEAD `b10284a240bdfdfcd98ef95f1ff79ebd5e4546ca` исправлен privileged live test восстановления mount intent после реального mount side effect и process death до durable journal transition.

- В тесте `tests/test_ext4_workspace_controller_live.py` wrapper с `side_effect` вызывает оригинальный `reconcile_initial_mount_intent`, сохраняет его фактический результат и возвращает его вызывающему коду.
- Проверка больше не читает `mock.return_value` при использовании `wraps`; она проверяет единственный сохранённый результат и `adopted_existing_mount=True`.
- Production code этим коммитом не менялся.
- После разрешённого пользователем close/reopen PR #13 оба workflow были повторно запущены на том же HEAD:
  - Validate standard run `48059274370` (#1261) — SUCCESS.
  - Linux sandbox probe run `48059274371` (#1187) — SUCCESS.
- Linux live step `Verify the production ext4 workspace controller with live systemd and loop devices` завершился SUCCESS; последующие watchdog durable-image cleanup и tmpfs-scope probes также SUCCESS.
- Полный общий unit-test suite прошёл в Validate standard; его пропуск внутри Linux workflow предусмотрен конфигурацией CI.
- PR #13 остался open/Draft, base `main`, HEAD не изменился на момент проверки; merge/release/deploy не выполнялись.

**Следующий этап:** adversarial matrix для mount-generation replacement, exhaustion, snapshot corruption/truncation и concurrent actors. Workspace quota остаётся выключенной.
