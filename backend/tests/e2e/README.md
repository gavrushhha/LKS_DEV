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
