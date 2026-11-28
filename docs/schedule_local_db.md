# Локальная БД расписания

Тестовая БД `lks_schedule_dev` работает в контейнере `lks-test-postgres` на DEV-сервере.
Источник `unisirius` используется только для чтения. Таблицы создаются миграциями Alembic.

Справочники: `schedule_group` — академические группы, `schedule_teacher` — преподаватели,
`schedule_room` — аудитории, `schedule_discipline` — дисциплины. Их `source_id`
соответствует идентификатору записи в Тандеме.

`schedule_snapshot` хранит состояние загрузки периода, `active_schedule_snapshot` —
указатель на опубликованную версию, `snapshot_schedule_entry` — занятия. Таблицы
`snapshot_entry_teacher`, `snapshot_entry_room`, `snapshot_entry_academic_group`,
`snapshot_entry_study_group`, `snapshot_entry_discipline` связывают занятия с данными
источника. Время занятий хранится в минутах от полуночи. Новый снимок становится активным
только после успешной загрузки.

Чтение через текущий сервис поддерживает один фильтр группы, преподавателя или аудитории.
Фильтр студента и пагинация пока не реализованы. Обновление справочников и запуск
периодического обновления на сервере требуют отдельной настройки.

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

Названия учебных потоков в локальном справочнике пока не сохраняются. Диаграмма отражает миграции до `20261128_04` и модели текущего проекта.
