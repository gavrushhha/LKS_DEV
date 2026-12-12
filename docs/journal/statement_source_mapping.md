# Источник электронной ведомости

Исследование 12.12.2026 через согласованный SSH доступ к `unisirius` выполнялось
только в `BEGIN READ ONLY` с `statement_timeout=5s`. Источник не изменялся;
секреты и персональные строки не выгружались. Проверены `information_schema.columns`
и `EXPLAIN` фактического SELECT reader с заведомо отсутствующим GUID.

## Доказанная структура

* `session_doc_t`: `id`, `guid_p`, `number_p`, `formingdate_p`, `fixationdate_p`,
  `closedate_p`, `documentstatus_id`, `discriminator`.
* `sessiondocumentstatus_t`: `id`, `code_p`; обнаружены noMark, partFill, fullFill,
  fixDocument, readyClose, closed. Эти значения не определяют права приложения.
* `session_doc_slot_t.document_id → session_doc_t.id`; слот имеет `id`,
  `cachedstudent_id`, `studentwpecaction_id`, `trynumber_p`.
* `session_slot_rating_data_t.slot_id → slot.id`: `partnumber_p`,
  `fixedcurrentratingaslong_p`, `allowed_p`.
* `session_mark_t.slot_id → slot.id`: `cachedmarkvalue_id`.
* `session_mark_rating_data_t.mark_id → mark.id`: `scoredpointsaslong_p`.

`EXPLAIN` подтвердил все имена и соединения. В плане используются индекс GUID
`uk_guid_sessiondocument` и индексы document/slot/mark; запрос возвращает шапку и
JSON строк одним SELECT на одном снимке. Агрегат без идентификаторов подтвердил
11 463 непустых GUID длиной 36 символов. Проверено наличие данных и плана, не
правильность результатов на персональной контрольной выборке.

Исследованные подтипы: bulletin (discriminator 664), retake (3243), sheet (1188),
list (536/3472). Один discriminator retake не различает первую и вторую пересдачу;
вид нельзя выбрать по названию таблицы. Настройки FIXATION_ONE_PPS и
SIMPLE_SIGNATURE — наблюдения источника, не решение открытой политики ЛКС.

Путь из `session_marks_ext_view`:
`slot.studentwpecaction_id → epp_student_wpe_part_t.id → studentwpe_id →
epp_student_wpe_t`, где есть student_id, registryelementpart_id, part_id.
В metadata источника отсутствуют FK, позволяющие однозначно сопоставить это
локальному offering. Локальная модель offering хранит UUID discipline/period,
teacher и строковый group_id, без внешних ключей sessionobject/registryelementpart.
Автоматическое равенство несопоставленных UUID и bigint не предполагается.

## Подключённый read-only reader

`TandemStatementSource` использует общий `TandemClient`: ограниченный read-only пул,
таймаут и бюджет запросов. По GUID выполняется реальный `STATEMENT_QUERY`, без SQL
из клиентского запроса. Конфигурация `STATEMENT_BINDINGS_FILE` — JSON объект,
ключ которого внешний GUID. Значение валидируется `StatementBinding`:

| Поле | Назначение |
| --- | --- |
| offering_id, period_id | Проверенные локальные UUID реализации и периода |
| version | Подтверждённая предметная версия; не вычисляется по датам |
| kind, discriminator | Вид и проверка подтипа, включая различение пересдач |
| discipline, period | Подтверждённые подписи дисциплины и периода |
| student_ids | source cachedstudent_id → UUID локального студента |
| student_groups | source cachedstudent_id → подтверждённая группа периода ведомости |
| mark_values | source cachedmarkvalue_id → значение применимой шкалы |
| rating_part_number | Выбранная часть рейтинга источника |
| rating_divisor, total_divisor | Подтверждённый масштаб сохранённых целочисленных значений |
| source_utc_offset_minutes | Подтверждённый часовой пояс naive дат/времени источника |

Нельзя подставлять текущую группу студента вместо исторической группы ведомости.
Имя берётся из локального journal_student, группа — только из проверенной карты.
Внешние slot_id сохраняются в строках. Даты без времени представляются полуночью
в явно указанном часовом поясе и затем переводятся в UTC с сохранением момента.
Naive timestamp получает подтверждённый source offset; aware timestamp сохраняет свой
момент при astimezone(UTC). Например, 12 декабря 00:00 +03:00 выдаётся как
11 декабря 21:00Z. Время подписи не выводится из даты фиксации.
Неоднозначные ratings/marks/totals, неизвестный студент/шкала, конфликт discriminator,
отсутствие карты или недоступность источника возвращают явный 503.
Несколько результатов в слоте не выбираются произвольным LIMIT 1.

Карта — конфигурационная граница, не готовый автоматический импорт всех ведомостей.
Её можно заменить адаптером подтверждённых внешних связей без изменения API,
сервиса или модели. Конфигурация с реальными персональными связями хранится вне Git.
В репозитории нет выдуманных production привязок. Множители/формула БРС не
угадываются; сохраняются только значения, преобразованные по подтверждённому масштабу.

## Оставшаяся техническая работа и внешние решения

Технически требуется завершить автоматический маппинг локального offering/периода
и исторических групп, выбор части рейтинга/вида пересдачи/масштаба, источник
предметной версии и контрольную сверку применимого скрипта БРС. Наличие доступных
таблиц и текста скриптов установлено; это работа интеграции, не запрос пользователю
назвать таблицы или предоставить скрипт. Готовой production карты пока нет, поэтому
default reader честно сообщает statement_mapping_unavailable.

Отдельно остаются решения Софьи по Q05–Q07: допустимые поля/стадии/переходы,
подпись/stub и зоны ответственности методиста. Исследование данных их не заменяет.
Производственные шаблоны PDF/Excel и маршруты НСИ требуют согласования и проверки.
Сводка/общий расчёт БРС отсутствуют в исходном main и не заменяются локальным
средневзвешенным алгоритмом. Живые S3, identity/access и доставка не проверены.
