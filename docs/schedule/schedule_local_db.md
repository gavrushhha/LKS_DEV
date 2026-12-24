# Локальная БД расписания

Тестовая БД `lks_schedule_dev` работает в контейнере `lks-test-postgres` на DEV-сервере.
Источник `unisirius` используется только для чтения. Таблицы создаются миграциями
Alembic в PostgreSQL-схеме `education`.

Справочники: `schedule_group` — академические группы, `schedule_teacher` — преподаватели,
`schedule_room` — аудитории, `schedule_discipline` — дисциплины. Их `source_id`
соответствует идентификатору записи в Тандеме. Для сортировки результатов поиска по числовому ID в
`repositories/dictionary_read.py` на каждом из четырёх справочников создан функциональный индекс
`ix_{table}_numeric_id` по `(CAST(source_id AS BIGINT), source_id)`.

В `education.bell_catalog` хранится одна строка с проверенными сетками `schedules`,
версией `revision`, отметкой последней успешной публикации `published_at` и признаком
сбоя последней загрузки `failed`. Загрузчики блокируют строку до чтения источника.
Смена версии и каталога выполняется в одной транзакции. Отсутствие отметки публикации
отличает начальное состояние от успешной загрузки пустого каталога.
Схема каталога не зависит от размещения старых снимков занятий в `public`.
[Порядок запуска и контракт](../../backend/README.md#звонковые-сетки).

`schedule_snapshot` хранит состояние загрузки периода, `active_schedule_snapshot` —
указатель на опубликованную версию, `snapshot_schedule_entry` — занятия. Таблицы
`snapshot_entry_teacher`, `snapshot_entry_room`, `snapshot_entry_academic_group`,
`snapshot_entry_study_group`, `snapshot_entry_discipline` связывают занятия с данными
источника. Время занятий хранится в минутах от полуночи. Новый снимок становится активным
только после успешной загрузки.

Данные хранятся снимками за отдельные периоды. Для опубликованного снимка создаётся запись в `active_schedule_snapshot`.

```mermaid
erDiagram
    schedule_snapshot ||--o{ snapshot_schedule_entry : содержит
    schedule_snapshot ||--o| active_schedule_snapshot : активен
    schedule_snapshot {
        uuid id PK
        string scope "фильтр и период"
        string status "loading, ready или failed"
        datetime started_at
        datetime completed_at
    }
    active_schedule_snapshot {
        string scope PK
        uuid snapshot_id FK
    }
    snapshot_schedule_entry {
        uuid snapshot_id PK,FK
        string source_id PK
        date lesson_date
        int pair_number
        string week_parity
        string lesson_type
        int start_minutes
        int end_minutes
        string activity
        string place
        string teachers
        string groups
        datetime source_updated_at
    }
```

```mermaid
erDiagram
    snapshot_schedule_entry ||--o{ snapshot_entry_teacher : преподаватели
    snapshot_schedule_entry ||--o{ snapshot_entry_room : аудитории
    snapshot_schedule_entry ||--o{ snapshot_entry_academic_group : академические_группы
    snapshot_schedule_entry ||--o{ snapshot_entry_study_group : потоки
    snapshot_schedule_entry ||--o{ snapshot_entry_discipline : дисциплины
```

У каждой таблицы связей составной ключ: `snapshot_id`, `entry_id` и ID соответствующей записи источника. Пара `(snapshot_id, entry_id)` ссылается на занятие. ID преподавателя, аудитории, академической группы и дисциплины сопоставляются с `source_id` локальных справочников; внешние ключи к справочникам не заданы.

| Локальный справочник | Поля |
|---|---|
| `schedule_group` | `source_id`, `title`, `short_title`, `archived` |
| `schedule_teacher` | `source_id`, `role_guid`, `last_name`, `first_name`, `middle_name`, `removal_date` |
| `schedule_room` | `source_id`, `number`, `title`, `building_source_id` |
| `schedule_discipline` | `source_id`, `title`, `number`, `user_code`, `source_guid` |

Названия учебных потоков в локальном справочнике пока не сохраняются. Диаграмма отражает миграцию `20261127_01` (схема `education` и функциональные индексы `CAST(source_id AS BIGINT)`) и текущие модели проекта. Очистка устаревших неактивных снимков со статусами `ready`, `failed` и зависших `loading` выполняется функцией `delete_old_snapshots` в `scripts/refresh_schedule.py`.
