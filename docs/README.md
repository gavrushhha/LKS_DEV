# Документы проекта

Начните с [канонического ТЗ](requirements/ТЗ_этап1_расписание_журнал.md),
[единой матрицы прав](permissions_matrix.md) и [стандартов разработки](coding_standards.md).
Только матрица определяет права. Области и ограничения отражены непосредственно в таблицах; чтение данных и
служебные полномочия проверяются отдельно.

| Раздел | Документы |
| --- | --- |
| Требования | [ТЗ в Markdown](requirements/ТЗ_этап1_расписание_журнал.md), исходные [DOCX](requirements/sources/ТЗ_этап1_расписание_журнал.docx) и [PDF](requirements/sources/ТЗ_этап1_расписание_журнал.pdf) |
| Контракт API | [Эталон OpenAPI](api/ЛКС_этап1_расписание_журнал.openapi.yaml), идентичная [backend-копия](../backend/openapi/openapi.yaml) |
| Задачи | [Локальный XLSX](backlog/ЛКС_этап1_бэклог.xlsx) и [приоритетные уточнения постановок](backlog/clarifications.md) |
| Расписание | [Снимки](schedule/schedule_snapshot_design.md), [локальная схема БД](schedule/schedule_local_db.md) |
| Журнал | [БРС и ведомости](journal/grading_and_statements.md), [текущий расчёт и импорт правил](journal/grading_calculation.md), [версии и workflow настроек](journal/grading_workflow.md), [ресурсные права журнала](journal-access.md), [аудит](journal-audit.md), [история](journal-history.md), [реализация доступа посещаемости](journal/attendance-access.md), [массовая посещаемость](journal/T9.1-attendance-bulk.md) |
| Зачётка | [Локальные проекции и импорт](journal/gradebook_storage.md), [история пересдач](journal/retake_history.md), [сверка итогового расчёта](journal/gradebook_reconciliation.md), [приёмка API](journal/gradebook_acceptance.md) |
| Тандем | [Чтение источника](integrations/tandem/tandem_read_interface.md), [исходящая шина](integrations/tandem/tandem_bus.md), [outbox](integrations/tandem/tandem_outbox.md), [планы SQL](integrations/tandem/tandem_explain_analyze.md), [пример bindings](integrations/tandem/tandem-bindings.example.json) |
| Архитектурные решения | [Read-only расписание](adr/0001-schedule-read-only.md), [режим доступа](adr/0002-tandem-access-mode.md), [мастер-система БРС/ведомостей](adr/0003-grading-statements-master.md) |
| История реализации | [Инфраструктура](file_reference/m1.md), [оценки](file_reference/t8.md) — исторические отчёты, не источники новых прав |

## Как обновлять

Актуальное ТЗ и предметные правила ведутся в Markdown. При расхождении с прежними
DOCX/PDF применяются Markdown-требования; для прав всегда первична матрица.
Исходники сохранены без изменений, различия DOCX/PDF описаны в конце ТЗ.
Локальный XLSX сохраняет исходные ID, сроки и оценки; поправки к задачам находятся
в `backlog/clarifications.md`. После изменения правил доступа обновляются
матрица, производные описания, обе копии OpenAPI и соответствующие проверки.
