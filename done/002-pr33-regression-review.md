# 002. Ревью регрессионных тестов PR #33

Проверен зафиксированный SHA `2321aab5cd7c4cadece11a296895142f1ab64e71`. На момент ревью HEAD [PR #33](https://github.com/aptimezhidov98-ops/AI-Development-Standard/pull/33) уже `a233031ca7ad857bfc6cf3f14b8f166ffae62e43`; выводы ниже относятся только к зафиксированному коммиту. Ревью статическое: тесты и workflow не запускались.

## 1. `pr --wait`: новый опрос после дедлайна

[Тест `test_wait_never_starts_another_poll_at_deadline`](https://github.com/aptimezhidov98-ops/AI-Development-Standard/blob/2321aab5cd7c4cadece11a296895142f1ab64e71/tests/test_project_controller.py#L344-L351) подменяет часы: дедлайн наступает сразу после сна. Он явно проверяет `read.call_count == 4`: два начальных чтения (PR и список файлов) и два запроса первого опроса (запуски CI и повторное чтение PR). Нового обращения к GitHub через подменённый `read` нет. Тест также проверяет `pending` и один сон на секунду. [Смежный тест](https://github.com/aptimezhidov98-ops/AI-Development-Standard/blob/2321aab5cd7c4cadece11a296895142f1ab64e71/tests/test_project_controller.py#L353-L359) проверяет, что первый опрос не стартует, если срок истёк при чтении метаданных.

**Оценка:** для исходной регрессии покрытия достаточно. Дополнительный сценарий: срок истекает внутри уже начатого опроса, который возвращает `pending`; проверить, что нет ни сна, ни следующего опроса. Это [отдельная ветка выхода](https://github.com/aptimezhidov98-ops/AI-Development-Standard/blob/2321aab5cd7c4cadece11a296895142f1ab64e71/scripts/project_controller.py#L241-L249).

## 2. `logs`: совпадение после обрезки

[Тест `test_deduplicates_visible_messages_after_truncation`](https://github.com/aptimezhidov98-ops/AI-Development-Standard/blob/2321aab5cd7c4cadece11a296895142f1ab64e71/tests/test_project_controller.py#L393-L398) передаёт две строки с общим префиксом длиной 397 символов и разными хвостами, плюс отдельную ошибку. Он проверяет точный список: одна общая обрезанная строка и одна отдельная ошибка, а также `truncated == true`.

**Оценка:** для исходной регрессии покрытия достаточно. Дополнительный сценарий: заполнить все 20 мест уникальными отображаемыми строками, затем подать дубликат после обрезки и новую уникальную строку. Имеет смысл проверить пограничный порядок обработки на лимите отдельно: [проверка дубликата предшествует проверке лимита](https://github.com/aptimezhidov98-ops/AI-Development-Standard/blob/2321aab5cd7c4cadece11a296895142f1ab64e71/scripts/project_controller.py#L301-L311).

## CI

[Validate standard, запуск №1597](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/50009370674): `completed / success`. Метаданные запуска подтверждают PR #33 и точный SHA `2321aab5cd7c4cadece11a296895142f1ab64e71`. Это результат уже выполненного CI в GitHub, не новый запуск.
