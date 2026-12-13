# Контракт проверяемой identity ведомостей и offering

Технический контракт ЛКС. Личная карта хранится вне Git и не задаёт новых прав.
Проверенный источник даёт journal GUID и epp_year_part GUID. В локальном Offering
есть curriculum_unit_id, teacher_id, group_id и period_id, но нет внешней identity
журнала/учебной части. Равенство UUID этих полей исходным GUID без контракта не
установлено. Создавать source GUID, брать произвольный journal или считать код
рабочего плана предметной версией ведомости запрещено.

Для интеграционного provider предлагается явная проверяемая запись:

| Поле | Тип и смысл |
| --- | --- |
| source_journal_guid | UUID реального journal источника |
| source_year_part_guid | UUID учебной части источника |
| offering_id, period_id | Подтверждённые UUID локальной реализации/периода |
| academic_group_source_ids | Строковые source_id академического Group справочника ЛКС |
| plan_group_guids | Отдельные GUID epp_real_edu_group, не подмена academic group |
| source_snapshot_ref | Подтверждённая ссылка/версия temporal состава, если доступна |
| valid_from, valid_to | Принятый интервал применимости, UTC; не выводится из текущего membership |

Provider обязан проверить локальный offering/period, отсутствие неоднозначности
source tuple и принадлежность всех строк принятой академической области. Его
результат не заменяет серверное назначение teacher/curator и access offering AND
все группы. Кардинальность journal→offering для объединённых групп/преподавателей
должна быть принята явно; универсальная 1:1 связь не предполагается.

Один исследованный поддерживаемый кандидат уже имеет однозначный source journal,
period и cache мостик к академической группе. Это позволяет подготовить проверенную
запись такого provider, но не доказывает локальную identity или полный исторический
состав. Личная карта для реальных студентов/ведомостей остаётся вне Git. До принятия
контракта runtime использует существующий явный StatementBinding и не заполняет
несопоставленные offering/period автоматически. Subject version, retake kind,
часть/масштаб и общий расчёт БРС остаются отдельными проверяемыми контрактами.


## Обязательная карта reader

Значение по source GUID содержит source_journal_guid, source_period_guid и source_slots:
ключ slot ID → wpe_id (численная строка), wpe_guid, academic_group_guid. Прежняя карта
без этих полей требует обновления и даёт контролируемый503. student_ids связывает
cachedstudent_id с personrole GUID локального студента, student_groups — с численным
academic group.id в ScheduleGroup.source_id. GUID группы не подменяет численный ID.

SELECT строит все пути через WPE/yearpart/journal и EXISTS membership, затем cache
academic группы, без произвольного LIMIT1 или удаления historical removed путей.
Дубли путей, приводящие к одной идентичности, допустимы; любая другая конечная
identity, несовпадение cachedstudent_id/w.student_id, GUID студента/WPE, журнала,
периода или группы отклоняются. Численный offering/period проверяется сервисом.
Это проверка текущих связей, не выдуманная историческая проекция.

664 допускает обычную,1188 — экзаменационный лист. Для list 536/3472 явные пары
причины code 8/GUID e2c3ed1b-bddf-47a3-b1fe-cf4c461cd7fb и code 2/GUID
5ae42dbe-c6ef-4927-b458-5395ba44dd04 требуют ППА2 и академразницу соответственно.
Остальные типы берутся из проверенной per-document карты; genericretake и trynumber
не классифицируются автоматически. Неизвестный/неподтверждённый вид не снабжают
выдуманным default. Предметная версия задаётся явно как строгое целое 1…2147483647 и проверяется API;
нет утверждения, будто source schema содержит универсальную subject version.

`python -m scripts.check_statement_bindings --source-guid UUID` проверяет новую карту
на настроенных LKS/Tandem read-only соединениях. --calculate дополнительно запускает
применимый общий расчёт без save/audit/outbox. Вывод — valid/kind/rows, без ID студентов,
оценок, SQL, DSN и содержимого скриптов. Карта хранится вне проекта/Git с ограниченным
доступом; настройки путей задаются STATEMENT_BINDINGS_FILE/STATEMENT_RATING_BINDINGS_FILE.


Для известной formingdate каждый academic путь подтверждается историей:
com_abs_history_element_t.owner_id=student.id → stud_prop_history_element_t по id,
grouplink_id=academic group.id. Проверяется одна и та же группа на начале и конце
дня, а также отсутствие иной/NULL группы во всём пересечении этого дня. Поэтому
день перевода или несколько исторических групп не выбираются случайно. Только
history_confirmed=true пути участвуют в карте; после этого конечная identity
остаётся единственной. При NULL formingdate дату не придумывают: допускается только
однозначный текущий путь с текущей локальной группой, неоднозначность даёт 503.
При подтверждённой исторической группе текущая JournalStudent.group_id её не заменяет.
Проверка исторической идентичности не расширяет права доступа.
