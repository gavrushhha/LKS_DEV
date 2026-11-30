# ЛКС: локальный снимок расписания — проект

Статус: реализован слой источника и локальных снимков (Т2). Актуальное поручение: получать расписание и справочники из Тандема в БД ЛКС, API читает из БД ЛКС. Редактирование источника Тандема и запись в него SQL не предусмотрены. ADR 0002 предлагал выбор реплики или снимка; решение о снимке уточняет прежнюю альтернативу.

## Реализованная основа

Подготовлены модели и единая миграция `20261127_01` в PostgreSQL-схеме `education`: `schedule_snapshot`, `snapshot_schedule_entry`, `active_schedule_snapshot`, таблицы связей (`snapshot_entry_teacher`, `snapshot_entry_room`, `snapshot_entry_study_group`, `snapshot_entry_discipline`, `snapshot_entry_academic_group`) и локальные справочники (`schedule_group`, `schedule_room`, `schedule_teacher`, `schedule_discipline`) с функциональными индексами `ix_{table}_numeric_id` по `(CAST(source_id AS BIGINT), source_id)`. Записи одной и той же пары могут существовать в нескольких снимках: ключ занятия — `(snapshot_id, source_id)`. Активный снимок выбирается отдельно для каждой области; составной внешний ключ `fk_active_snapshot_scope` не позволяет указать снимок другой области.

Таблицы связей `snapshot_entry_*` связывают занятие конкретного снимка с ID преподавателей, помещений, учебных потоков, академических групп и дисциплин Тандема. Наличие записи в локальном справочнике не гарантируется, так как загрузки выполняются независимо; внешние ключи на справочники не добавлены.

Реализованы оба режима синхронизации расписания:
* точечная загрузка ограниченной области (`sync_schedule_snapshot`) с рекурсивным дроблением периода при достижении лимита источника (`200` строк) и атомарным переключением указателя;
* постраничная загрузка полного периода (`sync_all_schedule_snapshot`) с курсором `(lesson_date, source_id)`, защитой от гонок при обновлении `ActiveScheduleSnapshot` (`ON CONFLICT (scope) DO UPDATE` и проверка актуальности указателя) и фиксацией статуса `failed` при ошибках и отмене (`CancelledError`);
* пакетная загрузка справочников (`sync_dictionary_page`, `sync_dictionary_batch`) и CLI-скрипты (`scripts/sync_all_schedule.py` с `--resume` и отдельной сессией на период, `scripts/sync_dictionaries.py`, `scripts/sync_schedule.py`, а также фоновый `scripts/refresh_schedule.py` с начальным заполнением через `fetch_bounds()` при пустой БД, корректной остановкой по `CancelledError` и очисткой устаревших `ready`, `failed` и зависших `loading` снимков в `delete_old_snapshots`).

Слой чтения реализован в `app/services/snapshot_read.py` (курсорная пагинация по `(lesson_date, source_id)` и `read_snapshot_links` с фильтрацией по `entry_ids`) и `app/repositories/dictionary_read.py` (ключевая пагинация по функциональным индексам `CAST(source_id AS BIGINT)`). Подключение к HTTP-роутам API выполняется на следующем этапе.

```mermaid
erDiagram
    schedule_snapshot ||--o{ snapshot_schedule_entry : "содержит"
    schedule_snapshot ||--o| active_schedule_snapshot : "указатель"
    schedule_snapshot {
        uuid id PK
        string scope
        string status
        timestamptz started_at
        timestamptz completed_at
    }
    snapshot_schedule_entry {
        uuid snapshot_id PK
        string source_id PK
        date lesson_date
        int pair_number
        int start_minutes
        int end_minutes
        timestamp source_updated_at
    }
    active_schedule_snapshot {
        string scope PK
        uuid snapshot_id FK
    }
```

## Общая схема

```mermaid
flowchart LR
    T["БД Тандема"] -->|"чтение"| S["Синхронизация"]
    S -->|"снимок"| L["БД ЛКС"]
    L -->|"чтение"| A["API расписания"]
    A --> U["Потребители"]
```

## Концептуальная схема данных

Эта диаграмма отражает общую целевую модель предметной области. Для слоя расписания и справочников её часть уже реализована в схеме `education` (`schedule_snapshot`, `snapshot_schedule_entry`, `active_schedule_snapshot`, `schedule_group`, `schedule_room`, `schedule_teacher`, `schedule_discipline` и `snapshot_entry_*`), а таблицы студентов и истории членства в учебных группах относятся к последующим этапам. ID источника сохраняются без изменения как строки.

```mermaid
erDiagram
    sync_run ||--o{ schedule_entry : "загрузила"
    schedule_entry ||--o{ schedule_teacher : "преподаватели"
    teacher ||--o{ schedule_teacher : "связан"
    schedule_entry ||--o{ schedule_room : "аудитории"
    room ||--o{ schedule_room : "связана"
    schedule_entry ||--o{ schedule_study_group : "учебные группы"
    study_group ||--o{ schedule_study_group : "связана"
    study_group ||--o{ study_group_member : "состав"
    student ||--o{ study_group_member : "состоит"
    academic_group ||--o{ student : "текущая группа"
    discipline ||--o{ schedule_entry : "дисциплина"

    sync_run {
        uuid id PK
        timestamptz started_at
        timestamptz completed_at
        string status
    }
    schedule_entry {
        string source_id PK
        date lesson_date
        int pair_number
        int starts_minutes
        int ends_minutes
        string discipline_id FK
        uuid sync_run_id FK
        timestamp source_updated_at
    }
    teacher {
        string source_id PK
        string full_name
    }
    room {
        string source_id PK
        string number
        string building
    }
    academic_group {
        string source_id PK
        string title
    }
    study_group {
        string source_id PK
        string title
    }
    student {
        string source_id PK
        string academic_group_id FK
    }
    discipline {
        string source_id PK
        string title
    }
    schedule_teacher {
        string schedule_entry_id FK
        string teacher_id FK
    }
    schedule_room {
        string schedule_entry_id FK
        string room_id FK
    }
    schedule_study_group {
        string schedule_entry_id FK
        string study_group_id FK
    }
    study_group_member {
        string study_group_id FK
        string student_id FK
        date removal_date
    }
```

Таблицы связей должны иметь составные уникальные ключи. `source_updated_at` в Тандеме имеет тип timestamp без часового пояса: не присваивать UTC без подтверждения. Для корректной истории переводов текущей академической группы недостаточно — нужна проверенная история членства. Чётность, отмены, актуальность версий, состав данных и правила правок подлежат уточнению; значения по умолчанию не должны выдавать неизвестное за подтверждённое.

## Синхронизация — предлагаемый подход

1. Чтение ограниченными выборками с read-only доступом. Выгрузка без фильтра по группе/преподавателю и периоду запрещена действующим ТЗ; для фоновой загрузки всех необходимых данных нужно согласовать отдельную стратегию и бюджет с владельцем Тандема.
2. Запись в отдельный набор данных ЛКС с отметкой запуска синхронизации. Повторная загрузка того же ID не должна создавать дубликаты.
3. После успешной загрузки всех страниц и связей область данных переключается атомарно. Ошибка не удаляет предыдущий рабочий снимок.
4. Исчезновение из частичной выборки не означает удаление; отмены, переносы и удаление обрабатывать только по согласованному правилу полной выборки конкретной области.
5. Фиксировать время последнего успешного обновления и ошибки, различать пустой результат и ошибку источника.

Для чтения и синхронизации реализованы постраничные выборки и защита конкурентной публикации: `sync_schedule_snapshot` дробит период при достижении лимита `200` строк, а `sync_all_schedule_snapshot` выгружает полный период страницами по курсору `(lesson_date, source_id)`. При сбое или отмене (`CancelledError`) снимок переводится в статус `failed`, прежний активный снимок сохраняется, а при одновременной публикации одной области переключение `ActiveScheduleSnapshot` защищено upsert-логикой и проверкой статуса. Начальная загрузка выполняется через `scripts/sync_all_schedule.py` и `scripts/sync_dictionaries.py`, периодическое обновление и автоинициализация пустой БД через `fetch_bounds()` — в `scripts/refresh_schedule.py`. Чтение реализовано в `snapshot_read.py` (с курсорной пагинацией) и `dictionary_read.py` (по функциональным индексам `CAST(source_id AS BIGINT)`); интеграционная проверка на PostgreSQL выполняется в `tests/integration/test_t2_postgres.py`.