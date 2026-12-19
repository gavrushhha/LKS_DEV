# Сквозная API-приёмка

Сценарии зачётки находятся в
`tests/integration/test_gradebook_api_e2e.py` рядом с общими PostgreSQL-фикстурами.
Они отмечены `e2e` и запускаются отдельно от integration-набора. Проверяется
настоящий HTTP/TCP через Uvicorn, штатные роутеры, DI, сервисы и PostgreSQL.
Тестовые ресурсы подключаются через `app.state`, lifespan инфраструктуры не
запускается. Identity/access — общая доверенная dev-заглушка, входные снимки
Тандема синтетические. Redis в этом наборе не подключён; регрессионные проверки
его кэша находятся в `test_gradebook_progress_postgres.py`.

Из `backend` с `LKS_GRADEBOOK_TEST_DSN` для отдельной PostgreSQL-базы
`*_gradebook_test`:

```powershell
python -m pytest -o addopts='' -q -m e2e tests/integration/test_gradebook_api_e2e.py --junitxml="$env:TEMP/lks-gradebook-e2e.xml"
```

CI выполняет этот набор отдельным шагом integration job и запрещает пустой
результат или пропуски. JUnit сохраняется в артефакте `gradebook-api-e2e`.
Состав проверок и границы приёмки — в
[чек-листе зачётки](../../../docs/journal/gradebook_acceptance.md).

## Справки о болезни

`tests/integration/test_sick_leave_api_e2e.py` проходит загрузку PDF/PNG/JPEG,
отправку, привязку пропусков, подготовку адресатов, outbox relay и скачивание.
Отдельно проверяет отказ без согласия, повторную отправку и права сотрудников.
Используются HTTP/TCP, PostgreSQL и S3; identity/access — серверная dev-политика,
получатель событий — локальный журнал теста.

Нужны `LKS_SICK_LEAVE_TEST_DSN` для отдельной БД `*_test` и
`LKS_SICK_LEAVE_S3_TEST_*` для существующего тестового bucket `*-test`.
CI выполняет отдельный обязательный запуск без пропусков и сохраняет
артефакт `sick-leave-api-e2e`.
Команды, результаты и границы — в [чек-листе справок](../../../docs/sick_leave_acceptance.md).
# Приёмка отчётов

`test_reports_acceptance.py` проверяет API с подменёнными источниками и очередью,
настоящим формированием файлов и локальным хранилищем. Ограничения описаны в
`docs/journal/reports_acceptance.md`.

