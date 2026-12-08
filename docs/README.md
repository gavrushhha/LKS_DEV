# Документы проекта

* `ТЗ_этап1_расписание_журнал.docx` — техническое задание этапа 1
* `ЛКС_этап1_расписание_журнал.openapi.yaml` — контракт API
* `backlog/ЛКС_этап1_бэклог.xlsx` — задачи и подзадачи с оценками
* `adr/` — архитектурные решения
* [journal-access.md](journal-access.md) — ресурсные права журнала, dev-политика и кэш решений
* [coding_standards.md](coding_standards.md) — стандарты оформления кода и Git-процесса (backend, frontend)
* [schedule_snapshot_design.md](schedule_snapshot_design.md) — проект и реализация локальных снимков расписания
* [schedule_local_db.md](schedule_local_db.md) — схема локальной БД расписания и справочников
* [tandem_read_interface.md](tandem_read_interface.md) — интерфейс чтения данных Тандема (справочники, расписание, открытые расхождения с OpenAPI)
* [tandem_bus.md](tandem_bus.md) — исходящие изменения через шину Тандем, настройка маршрутов и проверка доставки
* [tandem_explain_analyze.md](tandem_explain_analyze.md) — планы выполнения (`EXPLAIN ANALYZE`) SQL-запросов Т2 на БД Тандема
* [journal-history.md](journal-history.md) — фильтры, пагинация и права чтения истории журнала

## Как обновлять

ТЗ и бэклог ведутся как артефакты: при изменении модели данных или контракта
обновляется сначала OpenAPI-спека, затем ТЗ, затем задачи в Трекере.

