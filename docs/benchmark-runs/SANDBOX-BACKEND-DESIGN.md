# Архитектура Sandbox Backend

**Статус:** проектное решение для обсуждения и последующей реализации.  
**Область:** generic benchmark runner в `scripts/agent_benchmark_generic.py`.  
**Важно:** этот документ описывает целевую архитектуру и не означает, что все платформенные backend уже реализованы.

**Фактическое состояние реализации:** Linux Bubblewrap launcher сейчас встроен непосредственно в `scripts/agent_benchmark_generic.py` (в `run_command`); он не подключён через отдельный backend adapter. `scripts/sandbox_backend.py` содержит типизированный протокол и неисполняющий fake для тестов, но не является production backend и не управляет реальным запуском. Windows execution sandbox пока не реализован; текущая Windows-проверка finalization намеренно завершается fail-closed. Не описывай этот протокол/fake как уже используемую runtime-архитектуру. Выделение реального backend adapter — отдельный рефакторинг, который не должен менять текущие гарантии или вводить небезопасный fallback.

## 1. Цель и граница доверия

Runner должен запускать candidate-код как недоверенный процесс и ограничивать последствия его выполнения. Проверки Python runtime, `unittest`, process groups и целостности артефактов остаются дополнительными мерами, но не являются границей безопасности.

Модель угроз предполагает, что candidate-код может:
- запускать дочерние процессы, менять их стандартные потоки и пытаться пережить завершение родителя;
- читать, создавать, менять и удалять файлы, доступные его учётной записи;
- пытаться выйти за пределы workspace через абсолютные пути, symlink, hard link и гонки файловой системы;
- открывать сетевые соединения и обращаться к локальным службам;
- потреблять CPU, память, диск, процессы и файловые дескрипторы;
- изменять Python runtime, тестовый runner, переменные окружения и файлы workspace;
- завершаться аварийно, зависать или намеренно ломать протокол обмена результатами.

Защищаемые активы:
- исходный код и данные пользователя вне выделенного workspace;
- токены, секреты, SSH-ключи, credentials и переменные CI;
- host OS, соседние процессы и локальные службы;
- эталонные fixture, доверенная конфигурация и итоговые артефакты;
- достоверность статуса benchmark.

Вне текущей цели: защита от уязвимостей ядра/гипервизора, аппаратных side-channel атак и физического доступа. Для особо враждебного кода предпочтительна отдельная одноразовая VM/микро-VM, а не только контейнер.

## 2. Основные архитектурные решения

1. **Разделить orchestration и execution.** Python runner формирует запрос и проверяет результат; отдельный backend создаёт и контролирует границу ОС.
2. **Fail closed.** Если backend отсутствует, не поддерживает обязательную capability или не может применить политику, запуск недоверенного кода запрещён. Автоматический fallback на обычный `subprocess.Popen` запрещён.
3. **Политика задаётся явно.** Отсутствие настройки не означает разрешение. Сеть по умолчанию выключена; workspace — единственная доступная область записи.
4. **Артефакты отделены от candidate.** Каталог итоговых доказательств, ключи/манифесты и доверенная конфигурация не монтируются в sandbox на запись.
5. **Никаких секретов в окружении candidate.** Backend получает минимальный allowlist переменных; секреты CI, GitHub token, домашний каталог и пользовательские credentials не передаются.
6. **Возможности проверяются до запуска.** Runner записывает фактический backend, версию, платформу и применённые ограничения; декларация конфигурации не считается доказательством применения.
7. **Никакого смешения платформ.** Каждая реализация backend имеет собственные тесты и заявленные версии ОС. Успех Linux CI не подтверждает Windows.

## 3. Контракт backend

Логический интерфейс (названия условные, реализация не создана):

- `probe(policy) -> BackendCapabilities`: проверяет доступность backend и обязательных механизмов.
- `prepare(request, policy) -> ExecutionHandle`: создаёт изолированное окружение, но ещё не запускает candidate-код.
- `start(handle) -> None`: запускает процесс уже внутри применённой границы.
- `wait(handle, timeout) -> ExecutionResult`: ожидает завершения и фиксирует exit code, timeout, сигналы и диагностические сведения.
- `terminate(handle, reason) -> TerminationResult`: завершает всю группу/контейнер, а не только leader process.
- `collect(handle, destination) -> ArtifactManifest`: после остановки sandbox копирует разрешённые результаты в доверенную область с проверкой типов файлов, путей и размеров.
- `cleanup(handle) -> None`: удаляет временные ресурсы; операция должна быть идемпотентной.

Минимальная структура запроса:
- argv как массив аргументов; shell string запрещён;
- фиксированный executable/toolchain из доверенной конфигурации;
- read-only input/fixture;
- отдельный writable workspace;
- отдельный временный каталог, если нужен;
- явный environment allowlist;
- обязательные положительные лимиты wall-clock, CPU, memory, process count, output bytes, disk bytes и open files; значения policy передаются backend и должны быть подтверждены как фактически применённые;
- сетевой режим `disabled` по умолчанию; если включён выборочный egress, capability network isolation всё равно обязательна;
- политика доступа к IPC/локальным сокетам;
- ожидаемые выходные каталоги и допустимые типы артефактов.

Policy contract содержит явные положительные лимиты wall-clock, CPU, memory, process count, disk, output bytes и open files. Запрос хранит argv только как tuple аргументов, а environment фиксируется неизменяемой копией; это защищает целостность orchestration данных, но не заменяет проверку допустимых переменных и фактическую изоляцию ОС. Результат должен включать: backend ID/version, host OS/version, применённые capabilities, exit status, timeout/termination reason, resource usage (если доступно), ограниченный stdout/stderr и manifest собранных артефактов. Ошибка применения обязательной политики — отдельный статус `SANDBOX_UNAVAILABLE`, не обычный benchmark failure и не PASS.

## 4. Обязательная политика изоляции

| Контроль | Требование |
|---|---|
| Процессы | Все потомки остаются внутри управляемой группы; завершение и cleanup охватывают всё дерево |
| Файлы | Candidate видит только минимальный read-only input и свой writable workspace |
| Артефакты | Доверенные manifest, baseline и итоговый каталог недоступны на запись candidate |
| Сеть | Полностью отключена по умолчанию; исключения только отдельной политикой и тестом |
| Секреты | Не передаются; environment allowlist, без наследования полного host environment |
| Привилегии | Не root/Administrator; без capabilities/admin groups; запрет privilege escalation |
| Ресурсы | Wall-clock, CPU, memory, process count, file descriptors, disk/output quotas |
| IPC | Не доступны host control sockets, Docker/container daemon sockets и произвольные локальные сокеты |
| Время/случайность | По возможности фиксируются или отражаются в метаданных для воспроизводимости |
| Cleanup | Выполняется при успехе, ошибке, timeout, отмене и аварии orchestrator |

Дополнительные требования к файловой системе:
- host workspace создаётся доверенной стороной с уникальным идентификатором запуска;
- input монтируется read-only;
- output/workspace — отдельная writable область;
- host root, home, repository checkout, credentials и сокеты не монтируются;
- запрещено следовать symlink при сборе артефактов; пути нормализуются и проверяются повторно;
- лимит размера и количества файлов применяется до копирования;
- candidate не может изменять конфигурацию sandbox или управляющий процесс.

## 5. Платформенные backend

### 5.1 Linux

Предпочтительный путь — rootless OCI/container runtime или эквивалентный изолированный launcher, который не требует выдачи candidate доступа к daemon socket.

Минимальная композиция:
- user, mount, PID, IPC, UTS и network namespaces (где поддерживаются);
- отдельный cgroup v2 subtree с лимитами CPU, memory, pids и учётом ресурсов;
- read-only root filesystem, отдельные bind mounts для read-only inputs и writable workspace;
- отключённая сеть и отсутствие host network;
- удалённые capabilities, `no_new_privs`, ограниченный seccomp profile;
- запрет доступа к host sockets, device nodes и host proc/sys сверх необходимого;
- непривилегированный UID/GID и запрет перехода к host credentials.

Seccomp — только один слой снижения поверхности системных вызовов, не самостоятельная sandbox. Namespaces/cgroups также требуют корректной конфигурации и проверки фактической изоляции. Если rootless runtime, user namespaces или cgroup limits недоступны, backend должен отказать в запуске, а не перейти к process group.

### 5.2 Windows

Job Object нужен для управления группой процессов, учёта и лимитов ресурсов, включая завершение процессов при закрытии последнего handle с `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`. Это не файловая или сетевая песочница.

Требования к запуску:
- создать Job Object и настроить лимиты до старта candidate;
- создать процесс suspended, назначить его в Job Object, проверить успешность назначения и только затем возобновить;
- не разрешать breakaway из job;
- включить kill-on-job-close и гарантированно закрывать последний управляющий handle при любом исходе;
- использовать отдельный ограниченный token (restricted token) и/или AppContainer с минимальными capabilities для ограничения доступа к файлам, реестру, IPC и сети;
- не передавать пользовательский профиль, credentials и host handles;
- если политика AppContainer/restricted token не может быть применена, не запускать untrusted candidate.

Нужно отдельно проверить совместимость с вложенными Job Objects на поддерживаемых версиях Windows и в CI runner. Нельзя считать один Job Object достаточным доказательством изоляции файлов и сети.

### 5.3 Неподдерживаемые платформы

Поддерживаемые целевые платформы проекта для sandbox backend: **только Linux и Windows**. macOS и любые другие платформы находятся вне целевой матрицы и имеют статус `unsupported` для запуска недоверенного candidate-кода. Обычный subprocess/process group не может автоматически считаться безопасным fallback.

## 6. Жизненный цикл запуска

1. Валидировать профиль, executable, argv, лимиты и policy.
2. Проверить backend capabilities и версию ОС.
3. Создать уникальный run directory с разделением trusted metadata, read-only inputs, writable workspace и output staging.
4. Подготовить sandbox и применить ограничения до исполнения candidate.
5. Проверить фактическое состояние: network disabled, mounts/ACLs, identity, resource limits, process containment.
6. Запустить candidate и собирать вывод с ограничением объёма.
7. При timeout/cancel/error завершить всю sandbox-группу и дождаться подтверждения остановки.
8. Убедиться, что ни один управляемый процесс не остался активным.
9. Собрать только разрешённые артефакты в trusted staging; проверить путь, тип, размер и manifest.
10. Записать подписываемый/хешируемый отчёт о backend и применённой политике.
11. Удалить sandbox и временные ресурсы; cleanup failure делает запуск неприемлемым.

В целевой архитектуре `HARNESS_PASS` для untrusted execution возможен только при успешном завершении candidate, acceptance tests, проверке evidence и подтверждённом применении обязательной sandbox policy. **Текущий legacy runner пока не применяет это правило и не имеет backend enforcement:** его `HARNESS_PASS` не доказывает изоляцию ОС. До внедрения backend его следует запускать только на доверенных fixture в отдельной disposable/изолированной среде; это эксплуатационное ограничение, а не технически enforced режим.

## 7. Adversarial test matrix

Каждый backend должен иметь собственные интеграционные тесты на реальной целевой ОС.

- Потомок продолжает работу после выхода родителя.
- Потомок перенаправляет stdout/stderr и удерживает дескрипторы/handles.
- Потомок пытается отделиться от группы/job.
- Тайм-аут и отмена завершают все процессы, а cleanup подтверждает отсутствие потомков.
- Чтение абсолютного пути за пределами workspace запрещено.
- Запись/удаление за пределами workspace запрещены.
- Symlink, hard link, junction/reparse point и path traversal не дают выйти за границу.
- Сетевые подключения наружу, loopback и доступ к host services запрещены.
- Чтение environment, home, SSH, Git credentials, CI token и daemon sockets невозможно.
- Fork bomb/process flood, memory exhaustion, CPU loop, disk fill и output flood ограничены.
- Попытка повысить привилегии или получить host namespace/handle блокируется.
- Candidate не может изменить доверенные manifest, baseline, конфигурацию и итоговые artifacts.
- Backend unavailable, capability mismatch и cleanup failure дают fail-closed статус.
- Повторные и параллельные запуски не пересекаются по workspace, process groups, mounts и artifacts.

Тесты должны проверять наблюдаемое состояние host после завершения, а не только код возврата runner.

## 8. CI и стратегия внедрения

- Общий unit-test слой проверяет сериализацию policy, lifecycle, статусы и обработку ошибок backend.
- Linux integration job запускается на поддерживаемом Linux runner с явно проверяемыми kernel/runtime capabilities.
- Windows integration job запускается на Windows runner и проверяет Job Object + security token/AppContainer.
- Отдельные integration jobs обязательны только для Linux и Windows; macOS не входит в проектный scope.
- CI не должен silently skip обязательные security tests: отсутствие capability приводит к отдельному `UNSUPPORTED/INFRASTRUCTURE_FAILURE`, а не зелёному security gate.
- Не запускать недоверенные fork PR с write permissions, secrets или privileged self-hosted runner.
- Для внешнего недоверенного кода предпочтительна одноразовая VM с уничтожением после каждого запуска.

Этапы:
1. Зафиксировать контракт и threat model (этот документ).
2. Реализовать backend interface и fake backend для unit tests, без изменения текущего runner path.
3. Прототипировать Linux backend и adversarial tests.
4. Добавить Windows backend и реальные Windows tests.
5. Подтвердить критерии поддержки Linux и Windows на соответствующих CI runners; остальные платформы оставить unsupported.
6. Перевести runner на обязательный backend только после всех acceptance gates; сохранить явный trusted-fixture режим для тестов, где sandbox не нужна.
7. Удалить или заблокировать небезопасный fallback для untrusted execution.

## 9. Критерии готовности

Sandbox backend нельзя объявлять готовым, пока:
- политика изоляции описана и проверена на каждой заявленной платформе;
- backend применяет её до запуска candidate;
- все обязательные adversarial tests проходят на целевой ОС;
- процессы не переживают cleanup;
- доступ к host files, secrets, network и IPC ограничен и проверен;
- resource limits реально действуют;
- отчёт отражает фактически применённые capabilities;
- отсутствие backend или отказ ограничения не приводит к запуску без изоляции;
- CI проверяет каждую заявленную платформу;
- документация не называет benchmark harness sandbox без этих доказательств.

## 10. Официальные источники

- Microsoft Learn — Job Objects: https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects
- Microsoft Learn — AssignProcessToJobObject: https://learn.microsoft.com/en-us/windows/win32/api/jobapi2/nf-jobapi2-assignprocesstojobobject
- Microsoft Learn — JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: https://learn.microsoft.com/en-us/windows/win32/api/winnt/ns-winnt-jobobject_basic_limit_information
- Linux Kernel — Seccomp BPF (документация прямо отмечает, что seccomp сам по себе не является sandbox): https://kernel.org/doc/html/latest/userspace-api/seccomp_filter.html
- Linux Kernel — cgroup v2: https://www.kernel.org/doc/html/latest/admin-guide/cgroup-v2.html
