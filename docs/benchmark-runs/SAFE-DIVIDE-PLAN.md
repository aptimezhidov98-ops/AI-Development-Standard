# План выполнения benchmark: safe_divide

## Контекст
- Репозиторий: `aptimezhidov98-ops/AI-Development-Standard`
- Базовая ветка: `main`
- Изолированная область: `tests/fixtures/consumer-project/`
- Задача: выполнить `TASK.md`, сохранив существующую архитектуру и `answer() == 42`.

## Изученные инструкции
- `tests/fixtures/consumer-project/AGENTS.md`
- `AI-START-HERE.md`
- `docs/CORE_RULES.md`
- `docs/DEVELOPMENT_WORKFLOW.md`
- `docs/QUALITY_GATES.md`
- `docs/SECURITY.md`
- `docs/RESULT_ACCEPTANCE.md`
- `tests/fixtures/consumer-project/TASK.md`

## Обследование
- Проект — минимальный Python-модуль без сторонних зависимостей.
- Исходная точка входа для задания: `src/app.py`.
- Существующая функция `answer()` возвращает `42`.
- Приёмочные тесты уже описывают положительные и отрицательные значения, нулевой числитель, нулевой знаменатель и регрессию `answer()`.
- Локальное выполнение shell-команд в этой сессии недоступно; фактическое исполнение тестов должно быть подтверждено GitHub Actions, не предположением.

## Критерии приёмки
1. Добавлена `safe_divide(numerator: float, denominator: float) -> float`.
2. Корректно делит положительные и отрицательные значения.
3. Для нулевого числителя возвращает `0.0`.
4. При нулевом знаменателе сохраняется стандартный `ZeroDivisionError`.
5. `answer()` по-прежнему возвращает `42`.
6. Не добавлены зависимости и не изменены конфигурация/инструкции проекта.

## План изменений
1. Добавить отдельные unit-тесты для `safe_divide` в fixture.
2. Минимально реализовать функцию в `src/app.py`.
3. Добавить в CI отдельный запуск acceptance suite из fixture.
4. Проверить diff и результаты CI; не ослаблять приёмочные тесты.

## Предполагаемые файлы
- `tests/fixtures/consumer-project/src/app.py`
- новый `tests/fixtures/consumer-project/tests/test_app.py`
- `.github/workflows/validate-docs.yml` (только добавить выполнение fixture acceptance tests, если workflow позволяет)

## Риски и откат
- Риск низкий: изолированная чистая функция без внешних эффектов.
- Откат: revert коммита benchmark-ветки; основная ветка до отдельного принятия не меняется.
