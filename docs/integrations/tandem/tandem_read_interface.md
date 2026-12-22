# Интерфейс чтения из Тандема (черновик)

Слой `app.source.tandem` предоставляет асинхронные функции чтения. Данные не записываются в БД Тандема и не копируются в БД ЛКС. Интерфейс и соответствие данным нужно согласовать с владельцами API и проверить на источнике.

## Подключение

```python
from app.source.tandem.client import TandemClient
from app.source.tandem.dictionary_reader import TandemDictionaryReader

client = TandemClient()
await client.connect()
try:
    reader = TandemDictionaryReader(client)
    group = await reader.group_by_id(123)
finally:
    await client.close()
```

Клиенту нужен DSN отдельного read-only пользователя в настройках приложения. Конкретные адреса и пароли в код или Git не добавляются. Права необходимо проверить на самой БД.

## Справочники

`TandemDictionaryReader(client)` возвращает dataclass, при отсутствии объекта — `None`:

| Метод | Параметры | Результат |
|---|---|---|
| `group_by_id` | `group_id: int` | `Group \| None`: `id`, `title`, `short_title`, `archived` |
| `room_by_id` | `room_id: int` | `Room \| None`: `id`, `number`, `title`, `building_id` |
| `teacher_by_id` | `teacher_id: int` | `Teacher \| None`: `id`, `role_guid`, `last_name`, `first_name`, `middle_name`, `removal_date` |
| `groups_page` | `after_id: int \| None`, `limit: int` | `list[Group]` |
| `rooms_page` | `after_id: int \| None`, `limit: int` | `list[Room]` |
| `teachers_by_name` | `first_name: str`, `last_name: str`, `after_id: int \| None`, `limit: int` | `list[Teacher]` |
| `disciplines_by_title` | `query: str`, `after_id: int \| None`, `limit: int` | `list[RegistryElement]` |
| `disciplines_page` | `after_id: int \| None`, `limit: int` | `list[RegistryElement]` |
| `registry_elements_page` | `after_id: int \| None`, `limit: int` | `list[RegistryElement]` |
| `teachers_page` | `after_id: int \| None`, `limit: int` | `list[Teacher]` |

Параметры страниц передаются по имени. `limit` по умолчанию 100, максимум 200. Результат упорядочен по числовому ID; для следующей страницы передать `int(items[-1].id)`. Последняя страница может содержать ровно `limit` элементов: следующая в таком случае окажется пустой. Автоматический фильтр архивных групп и выбывших преподавателей отсутствует. Отсутствующие ФИО и названия могут быть `None`.

Входные ID — положительные целые PostgreSQL bigint; выходные ID представлены строками. UUID роли преподавателя возвращается отдельно и его заполненность и уникальность на всех данных не подтверждены. В локально сохранённой ветке T5 модель ответа ожидает UUID и метод `fetch(kind)` без пагинации: прямой совместимости нет, формат и адаптацию нужно согласовать. Поиск преподавателей по имени и фамилии точный, без учёта регистра, может вернуть несколько совпадений и включает выбывших. `registry_elements_page` возвращает общие записи реестра; `disciplines_page` отбирает записи, связанные с `epp_reg_discipline_t`. Какое поле является кодом API и какие дисциплины следует исключать, пока не подтверждено. `disciplines_by_title` ищет буквальную подстроку названия без учёта регистра; пустой запрос отклоняется; поиск по коду не реализован. Все запросы справочников проверены с `EXPLAIN ANALYZE` на `unisirius` (см. [tandem_explain_analyze.md](tandem_explain_analyze.md)): запросы с пагинацией по ID (`GROUPS_PAGE`, `ROOMS_PAGE`, `DISCIPLINES_PAGE`, `REGISTRY_ELEMENTS_PAGE`, `TEACHERS_PAGE`) и точечные чтения (`*_BY_ID`) укладываются в 0.08–15 мс, но `TEACHERS_BY_NAME` (`14.8 мс`) и `DISCIPLINES_BY_TITLE` (`12.5–25.3 мс`) выполняют `Seq Scan` по `identitycard_t` (11 404 строки) и `epp_reg_base_t` (11 012 строк) из-за `lower(...)` и `strpos(lower(...))` — при росте таблиц или частоты поиска это потребует функциональных/триграммных индексов или согласования с DBA.

## Расписание

`TandemScheduleReader(client)` предоставляет следующие методы чтения:

* `fetch_bounds() -> tuple[date, date] | None` — возвращает первую и последнюю даты занятий актуальной версии (`primary_p IS TRUE AND archival_p IS FALSE`), либо `None`, если границы отсутствуют.
* `fetch_all(date_from, date_to, *, after_date, after_id=0, limit=200) -> list[dict[str, Any]]` — постраничное чтение всей актуальной версии за период (не более 92 дней) по курсору `(after_date, after_id)` в пределах периода (`limit` 1–200).
* `fetch(kind, source_id, date_from, date_to, limit=50) -> list[dict[str, Any]]` — возвращает исходные строки расписания по одному фильтру (`group`, `teacher`, `room` или `student`) и положительному `source_id`. Период включителен, максимум 92 дня; `limit` 1–200.
* `fetch_core(kind, source_id, date_from, date_to, limit=50) -> list[ScheduleCore]` — преобразует строки в подтверждённые поля `ScheduleCore`: `id`, `date`, `pair_number` (`int | None`), `starts_at`, `ends_at`, `updated_at`, `fetched_at`, `lesson_type`, `source_lesson_type_codes`. Поле `source_lesson_type_codes` (`tuple[str, ...]`) сохраняет исходные коды `epp_group_type_t.code_p` даже тогда, когда `lesson_type` равен `None` (код не сопоставлен или неоднозначен). Номер пары может отсутствовать для события без звонка. Структура не является полным API-ответом.
* `fetch_mapped(kind, source_id, date_from, date_to, limit=50) -> list[ScheduleProjection]` — преобразует строки в `ScheduleProjection` и одним дополнительным запросом (`SCHEDULE_REFERENCE_NAMES`) дозагружает названия связанных объектов (`teacher`, `room`, `study_group`, `discipline`, `academic_group`).
* `fetch_historical_group_ids(event_id, event_date) -> tuple[str, ...]` — возвращает строковые ID академических групп для занятия на указанную дату по истории статусов и групп студентов (`stud_prop_history_element_t`, `com_abs_history_element_t`, `studentstatus_t`, исключая отчисленных по приказам).

`SCHEDULE_BY_STUDENT` выровнен с `SCHEDULE_BY_GROUP` (проверяет актуальный статус `('а', 'аоб')` и отсутствие проведённых приказов об отчислении на дату занятия).

По итогам оптимизации SQL и финальных замеров `EXPLAIN ANALYZE` на `unisirius` (см. [tandem_explain_analyze.md](tandem_explain_analyze.md)):

* `SCHEDULE_BY_GROUP` (06–19.12.2026, 46 строк): **27.7 мс** (вместо 593.1 мс до оптимизации; `Shared Hit` снижен с 410 753 до 12 925); на горизонте 92 дней и крупной группе из 60 студентов (`LIMIT 200`, 193 строки) — **147.3 мс** (вместо 4 176.9 мс).
* Остальные запросы также сняты в `EXPLAIN ANALYZE` на `unisirius`: `SCHEDULE_BY_STUDENT` — 14.2 мс (97.1 мс за 92 дн.), `SCHEDULE_BY_TEACHER` — 5.9 мс, `SCHEDULE_BY_ROOM` — 7.9 мс, `SCHEDULE_BOUNDS` — 55.6 мс, `SCHEDULE_ALL` (`LIMIT 200`) — 51.9 мс, `SCHEDULE_REFERENCE_NAMES` — 1.8 мс, `HISTORICAL_EVENT_GROUPS` — 1.6 мс.

Условия согласования для перечисленных запросов расписания приведены в [отчёте о замерах](tandem_explain_analyze.md). Для [выгрузки учебной нагрузки](../../journal/reports_acceptance.md#выгрузка-нагрузки-по-группе) действуют отдельные условия. Замеры отражают одиночные прогоны (не p95 под нагрузкой). Основная версия с пустыми датами рассматривается как не имеющая соответствующих границ — это предположение требует подтверждения. Не подтверждены семантика отмен, чётность, история состава групп и часовой пояс времени обновления. Эндпоинты API к функциям пока не подключены.

## Открытые расхождения с `backend/openapi/openapi.yaml` (для решения в T4)

1. **`Ref.id` (UUID vs `bigint`)**: в `openapi.yaml` поле `Ref.id` имеет `format: uuid`, тогда как Тандем возвращает числовые `bigint` ID в виде строк (`str(source_id)`), а заполненность и уникальность `Teacher.role_guid` / `RegistryElement.guid` на всех данных не подтверждены.
2. **Множественность связей (`ScheduleEntry` vs M:N в Тандеме)**: `ScheduleEntry` в `openapi.yaml` ожидает одиночные `discipline`, `group`, `teacher`, `room` (`Ref | None`), тогда как связи M:N в Тандеме (`ttevent2pps_t`, `ttevent2place_t`, `ttevent2realedugroup_t`, `academic_group_ids`, `discipline_ids`) могут содержать несколько значений. В T4 нужно решить: сворачивать/выбирать основное значение или расширять схему API.
3. **Обязательность `pair_number`**: в `openapi.yaml` поле `ScheduleEntry.pair_number` обязательно и имеет ограничения `integer (1..10)`, тогда как `sc_bell_entry.number_p` в Тандеме может быть `None` (события без записи звонкового расписания) — в `ScheduleCore` используется `pair_number: int | None`.
4. **Семантика `week_parity`**: в `openapi.yaml` поле `ScheduleEntry.week_parity` имеет `enum: [odd, even, every]` со значением по умолчанию `"every"`, тогда как справочник `epp_c_week_alternation_t` даёт только чётность календарной недели (`"1"` → `even`, `"2"` → `odd`), но не признак того, повторяется ли занятие каждую неделю (`"every"`), поэтому `ScheduleProjection.week_parity` имеет тип `str | None`.
5. **Поле `subgroup`**: в `openapi.yaml` ожидается `ScheduleEntry.subgroup: int | None`, но в Тандеме доступно только текстовое название учебной группы/потока `epp_real_edu_group_t.title_p` (передаётся через `study_group`), без подтверждённого целочисленного номера подгруппы.
6. **Отмена занятий (`include_cancelled` / `is_cancelled` / `cancellation_reason`)**: по данным источника отменённые занятия удаляются из актуальной версии расписания Тандема; отдельный флаг отмены или колонка причины отмены в БД не подтверждены.
7. **Часовой пояс `source.updated_at`**: колонка `ttevent_t.sysupdatedate_p` имеет тип `timestamp without time zone`, тогда как `source.updated_at` в `openapi.yaml` ожидает `date-time` (ISO 8601 с часовым поясом).
