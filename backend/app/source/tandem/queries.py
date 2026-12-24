"""Параметризованные запросы к данным Тандема."""
# Аргументы: ID, начальная и конечная даты, ограничение строк.
# Дата окончания включается целиком. Поля сверены с метаданными БД unisirius.

BELL_SCHEDULES = """
SELECT b.id, b.title_p, e.schedule_id, e.number_p, e.starttime_p, e.endtime_p
FROM sc_bell b
LEFT JOIN sc_bell_entry e ON e.schedule_id = b.id
WHERE b.active_p IS TRUE
ORDER BY b.id, e.number_p
"""

# Общие CTE исключений и пакетного расчёта академических групп на дату занятия.
_EXCLUDED_STUDENTS_CTE = """
excluded_stu AS MATERIALIZED (
    SELECT ext.entity_id AS student_id, min(x.d) AS exclude_date
    FROM (
        SELECT id, date_p::date AS d FROM excludestuextract_t WHERE date_p IS NOT NULL
        UNION ALL
        SELECT id, excludedate_p::date AS d FROM excludestulistextract_t WHERE excludedate_p IS NOT NULL
    ) x
    JOIN abstractstudentextract_t ext ON ext.id = x.id
    WHERE ext.committed_p IS TRUE
    GROUP BY ext.entity_id
)
""".strip()

ACTIVE_EVENT_PREDICATES = """
      v.primary_p IS TRUE AND v.archival_p IS FALSE
      AND e.date_p >= $2::date AND e.date_p < ($3::date + 1)
      AND (v.datefrom_p IS NULL OR e.date_p >= v.datefrom_p)
      AND (v.dateto_p IS NULL OR e.date_p <= v.dateto_p)
""".strip()

_EVENT_TAIL_CTES = """
event_students AS MATERIALIZED (
    SELECT me.id AS event_id, me.date_p, r.student_id
    FROM matched_events me
    JOIN ttevent2realedugroup_t eg ON eg.event_id = me.id
    JOIN epp_rgrp_row_t r ON r.group_id = eg.realedugroup_id
    WHERE r.removaldate_p IS NULL OR r.removaldate_p >= me.date_p
),
distinct_students AS MATERIALIZED (
    SELECT DISTINCT student_id FROM event_students
),
student_histories AS MATERIALIZED (
    SELECT base.owner_id AS student_id, base.datefrom_p, base.dateto_p, h.grouplink_id
    FROM distinct_students ds
    JOIN com_abs_history_element_t base ON base.owner_id = ds.student_id
    JOIN stud_prop_history_element_t h ON h.id = base.id
    JOIN studentstatus_t status ON status.id = h.statuslink_id
    WHERE h.grouplink_id IS NOT NULL
      AND status.shorttitle_p IN ('а', 'аоб')
      AND base.datefrom_p < ($3::date + 1)::timestamp
      AND (base.dateto_p IS NULL OR base.dateto_p >= ($2::date + 1)::timestamp)
),
event_academic_groups AS MATERIALIZED (
    SELECT es.event_id,
           ARRAY_AGG(DISTINCT sh.grouplink_id ORDER BY sh.grouplink_id) AS academic_group_ids
    FROM event_students es
    JOIN student_histories sh ON sh.student_id = es.student_id
    LEFT JOIN excluded_stu ex ON ex.student_id = es.student_id
    WHERE sh.datefrom_p < (es.date_p + 1)::timestamp
      AND (sh.dateto_p IS NULL OR sh.dateto_p >= (es.date_p + 1)::timestamp)
      AND (ex.exclude_date IS NULL OR ex.exclude_date > es.date_p)
    GROUP BY es.event_id
)
SELECT e.id, e.date_p, e.bellentrynumber_p, e.starttime_p, e.endtime_p,
       e.activity_p, e.place_p, e.pps_p, e.students_p, e.sysupdatedate_p,
       ARRAY(SELECT DISTINCT a.code_p FROM epp_c_week_characteristics_t w
             JOIN epp_c_week_alternation_t a ON a.id = w.alternation_id
             WHERE e.date_p >= w.datefrom_p::date AND e.date_p <= w.dateto_p::date
               AND (e.eppyear_id IS NULL OR w.eppyear_id = e.eppyear_id)
               AND a.code_p IS NOT NULL ORDER BY a.code_p) AS week_alternation_codes,
       ARRAY(SELECT DISTINCT p.pps_id FROM ttevent2pps_t p
             WHERE p.event_id = e.id AND p.pps_id IS NOT NULL ORDER BY p.pps_id) AS teacher_ids,
       ARRAY(SELECT DISTINCT p.place_id FROM ttevent2place_t p
             WHERE p.event_id = e.id AND p.place_id IS NOT NULL ORDER BY p.place_id) AS room_ids,
       ARRAY(SELECT DISTINCT g.realedugroup_id FROM ttevent2realedugroup_t g
             WHERE g.event_id = e.id AND g.realedugroup_id IS NOT NULL
             ORDER BY g.realedugroup_id) AS study_group_ids,
       COALESCE(ag.academic_group_ids, '{}'::bigint[]) AS academic_group_ids,
       ARRAY(SELECT DISTINCT d.id FROM ttevent2realedugroup_t eg
             JOIN epp_real_edu_group_t g ON g.id = eg.realedugroup_id
             JOIN epp_reg_element_part_t part ON part.id = g.activitypart_id
             JOIN epp_reg_discipline_t d ON d.id = part.registryelement_id
             WHERE eg.event_id = e.id ORDER BY d.id) AS discipline_ids,
       ARRAY(SELECT DISTINCT t.code_p FROM ttevent2realedugroup_t eg
             JOIN epp_real_edu_group_t g ON g.id = eg.realedugroup_id
             JOIN epp_group_type_t t ON t.id = g.type_id
             WHERE eg.event_id = e.id AND t.code_p IS NOT NULL
             ORDER BY t.code_p) AS lesson_type_codes
FROM matched_events e
LEFT JOIN event_academic_groups ag ON ag.event_id = e.id
ORDER BY __ORDER_BY__
""".strip()


def _build_schedule_query(
    *,
    prefix_ctes: str = "",
    matched_events_sql: str,
    final_order: str = "e.date_p, e.bellentrynumber_p, e.id",
) -> str:
    """Собрать запрос расписания с общим пакетным расчётом академических групп."""
    extra = ",\n" + prefix_ctes.strip() if prefix_ctes.strip() else ""
    tail = _EVENT_TAIL_CTES.replace("__ORDER_BY__", final_order)
    return (
        "WITH "
        + _EXCLUDED_STUDENTS_CTE
        + extra
        + ",\nmatched_events AS MATERIALIZED (\n"
        + matched_events_sql.strip()
        + "\n),\n"
        + tail
    )


def _standard_matched_events(filter_condition: str, *, order_by: str = "e.date_p, b.number_p, e.id") -> str:
    """Построить отбор занятий актуальной версии по условию фильтрации."""
    return (
        """
    SELECT e.id, e.date_p, b.number_p AS bellentrynumber_p, e.starttime_p, e.endtime_p,
           e.activity_p, e.place_p, e.pps_p, e.students_p, e.sysupdatedate_p,
           v.eppyear_id
    FROM ttevent_t e
    LEFT JOIN sc_bell_entry b ON b.id = e.bellentry_id
    JOIN timetableversion_t v ON v.id = e.timetableversion_id
    WHERE __ACTIVE_EVENT_PREDICATES__
      AND __FILTER_CONDITION__
    ORDER BY __ORDER_BY__
    LIMIT $4
    """.replace("__ACTIVE_EVENT_PREDICATES__", ACTIVE_EVENT_PREDICATES)
        .replace("__FILTER_CONDITION__", filter_condition)
        .replace("__ORDER_BY__", order_by)
    )


SCHEDULE_BOUNDS = """
SELECT min(e.date_p) AS first_date, max(e.date_p) AS last_date
FROM ttevent_t e JOIN timetableversion_t v ON v.id = e.timetableversion_id
WHERE v.primary_p IS TRUE AND v.archival_p IS FALSE
  AND (v.datefrom_p IS NULL OR e.date_p >= v.datefrom_p)
  AND (v.dateto_p IS NULL OR e.date_p <= v.dateto_p)
"""

# Страницы всей актуальной версии: курсор — дата и числовой ID занятия.
SCHEDULE_ALL = _build_schedule_query(
    matched_events_sql=_standard_matched_events(
        "(e.date_p, e.id) > ($5::date, $1::bigint)",
        order_by="e.date_p, e.id",
    ),
    final_order="e.date_p, e.id",
)

SCHEDULE_BY_TEACHER = _build_schedule_query(
    matched_events_sql=_standard_matched_events(
        "EXISTS (SELECT 1 FROM ttevent2pps_t p WHERE p.event_id = e.id AND p.pps_id = $1)"
    )
)

SCHEDULE_BY_ROOM = _build_schedule_query(
    matched_events_sql=_standard_matched_events(
        "EXISTS (SELECT 1 FROM ttevent2place_t p WHERE p.event_id = e.id AND p.place_id = $1)"
    )
)

# Для студента проверяются статус ('а', 'аоб') и отсутствие приказов об отчислении на дату занятия.
SCHEDULE_BY_STUDENT = _build_schedule_query(
    prefix_ctes="""
student_windows AS MATERIALIZED (
    SELECT base.owner_id AS student_id, base.datefrom_p, base.dateto_p, ex.exclude_date
    FROM com_abs_history_element_t base
    JOIN stud_prop_history_element_t h ON h.id = base.id
    JOIN studentstatus_t status ON status.id = h.statuslink_id
    LEFT JOIN excluded_stu ex ON ex.student_id = base.owner_id
    WHERE base.owner_id = $1
      AND status.shorttitle_p IN ('а', 'аоб')
      AND base.datefrom_p < ($3::date + 1)::timestamp
      AND (base.dateto_p IS NULL OR base.dateto_p >= ($2::date + 1)::timestamp)
      AND (ex.exclude_date IS NULL OR ex.exclude_date > $2::date)
)
""",
    matched_events_sql=_standard_matched_events(
        """EXISTS (
        SELECT 1 FROM ttevent2realedugroup_t eg
        JOIN epp_rgrp_row_t r ON r.group_id = eg.realedugroup_id
        JOIN student_windows sw ON sw.student_id = r.student_id
        WHERE eg.event_id = e.id AND r.student_id = $1
          AND (r.removaldate_p IS NULL OR r.removaldate_p >= e.date_p)
          AND sw.datefrom_p < (e.date_p + 1)::timestamp
          AND (sw.dateto_p IS NULL OR sw.dateto_p >= (e.date_p + 1)::timestamp)
          AND (sw.exclude_date IS NULL OR sw.exclude_date > e.date_p)
    )"""
    ),
)

# Общая для расписания и нагрузки привязка академической группы к потоку на дату события.
_GROUP_EVENTS_CTE = """
group_students AS MATERIALIZED (
    SELECT base.owner_id AS student_id,
           base.datefrom_p,
           base.dateto_p,
           ex.exclude_date
    FROM stud_prop_history_element_t h
    JOIN studentstatus_t status ON status.id = h.statuslink_id
    JOIN com_abs_history_element_t base ON base.id = h.id
    LEFT JOIN excluded_stu ex ON ex.student_id = base.owner_id
    WHERE h.grouplink_id = $1
      AND status.shorttitle_p IN ('а', 'аоб')
      AND base.datefrom_p < ($3::date + 1)::timestamp
      AND (base.dateto_p IS NULL OR base.dateto_p >= ($2::date + 1)::timestamp)
      AND (ex.exclude_date IS NULL OR ex.exclude_date > $2::date)
),
group_edu_rows AS MATERIALIZED (
    SELECT r.group_id, gs.student_id, gs.datefrom_p, gs.dateto_p, gs.exclude_date, r.removaldate_p
    FROM group_students gs
    JOIN epp_rgrp_row_t r ON r.student_id = gs.student_id
    WHERE r.removaldate_p IS NULL OR r.removaldate_p >= $2::date
),
matched_event_ids AS (
    SELECT DISTINCT e.id__FLOW__
    FROM ttevent_t e
    JOIN timetableversion_t v ON v.id = e.timetableversion_id
    JOIN ttevent2realedugroup_t eg ON eg.event_id = e.id
    JOIN group_edu_rows gr ON gr.group_id = eg.realedugroup_id
    WHERE __ACTIVE_EVENT_PREDICATES__
      AND (gr.removaldate_p IS NULL OR gr.removaldate_p >= e.date_p)
      AND gr.datefrom_p < (e.date_p + 1)::timestamp
      AND (gr.dateto_p IS NULL OR gr.dateto_p >= (e.date_p + 1)::timestamp)
      AND (gr.exclude_date IS NULL OR gr.exclude_date > e.date_p)
)
""".replace("__ACTIVE_EVENT_PREDICATES__", ACTIVE_EVENT_PREDICATES)

WORKLOAD_EVENTS_CTE = (
    "WITH " + _EXCLUDED_STUDENTS_CTE + ",\n" + _GROUP_EVENTS_CTE.replace("__FLOW__", ", eg.realedugroup_id")
)

SCHEDULE_BY_GROUP = _build_schedule_query(
    prefix_ctes=_GROUP_EVENTS_CTE.replace("__FLOW__", ""),
    matched_events_sql="""
    SELECT e.id, e.date_p, b.number_p AS bellentrynumber_p, e.starttime_p, e.endtime_p,
           e.activity_p, e.place_p, e.pps_p, e.students_p, e.sysupdatedate_p,
           v.eppyear_id
    FROM matched_event_ids m
    JOIN ttevent_t e ON e.id = m.id
    JOIN timetableversion_t v ON v.id = e.timetableversion_id
    LEFT JOIN sc_bell_entry b ON b.id = e.bellentry_id
    ORDER BY e.date_p, b.number_p, e.id
    LIMIT $4
    """,
)

GROUP_BY_ID = """
SELECT id, title_p, shorttitle_p, archival_p
FROM group_t
WHERE id = $1
LIMIT 1
"""

ROOM_BY_ID = """
SELECT id, number_p, title_p, cachedbuilding_id
FROM places_place
WHERE id = $1
LIMIT 1
"""

GROUPS_PAGE = """
SELECT id, title_p, shorttitle_p, archival_p
FROM group_t
WHERE ($1::bigint IS NULL OR id > $1)
ORDER BY id
LIMIT $2
"""

ROOMS_PAGE = """
SELECT id, number_p, title_p, cachedbuilding_id
FROM places_place
WHERE ($1::bigint IS NULL OR id > $1)
ORDER BY id
LIMIT $2
"""

TEACHER_BY_ID = """
SELECT t.id, r.guid_p, c.lastname_p, c.firstname_p, c.middlename_p, t.removaldate_p
FROM pps_entry_base_t t
JOIN personrole_t r ON r.id = t.id
LEFT JOIN person_t p ON p.id = r.person_id
LEFT JOIN identitycard_t c ON c.id = p.identitycard_id
WHERE t.id = $1
LIMIT 1
"""

TEACHERS_PAGE = """
SELECT t.id, r.guid_p, c.lastname_p, c.firstname_p, c.middlename_p, t.removaldate_p
FROM pps_entry_base_t t
JOIN personrole_t r ON r.id = t.id
LEFT JOIN person_t p ON p.id = r.person_id
LEFT JOIN identitycard_t c ON c.id = p.identitycard_id
WHERE ($1::bigint IS NULL OR t.id > $1)
ORDER BY t.id
LIMIT $2
"""

TEACHERS_BY_NAME = """
SELECT t.id, r.guid_p, c.lastname_p, c.firstname_p, c.middlename_p, t.removaldate_p
FROM pps_entry_base_t t
JOIN personrole_t r ON r.id = t.id
JOIN person_t p ON p.id = r.person_id
JOIN identitycard_t c ON c.id = p.identitycard_id
WHERE lower(c.firstname_p) = lower($1) AND lower(c.lastname_p) = lower($2)
  AND ($3::bigint IS NULL OR t.id > $3)
ORDER BY t.id
LIMIT $4
"""

REGISTRY_ELEMENTS_PAGE = """
SELECT id, title_p, number_p, usercode_p, guid_p
FROM epp_reg_base_t
WHERE ($1::bigint IS NULL OR id > $1)
ORDER BY id
LIMIT $2
"""

DISCIPLINES_PAGE = """
SELECT b.id, b.title_p, b.number_p, b.usercode_p, b.guid_p
FROM epp_reg_base_t b
JOIN epp_reg_discipline_t d ON d.id = b.id
WHERE ($1::bigint IS NULL OR b.id > $1)
ORDER BY b.id
LIMIT $2
"""

DISCIPLINES_BY_TITLE = """
SELECT b.id, b.title_p, b.number_p, b.usercode_p, b.guid_p
FROM epp_reg_base_t b
JOIN epp_reg_discipline_t d ON d.id = b.id
WHERE strpos(lower(b.title_p), lower($1)) > 0
  AND ($2::bigint IS NULL OR b.id > $2)
ORDER BY b.id
LIMIT $3
"""

SCHEDULE_REFERENCE_NAMES = """
SELECT 'teacher' AS kind, t.id AS source_id,
       NULLIF(trim(concat_ws(' ', c.lastname_p, c.firstname_p, c.middlename_p)), '') AS name
FROM pps_entry_base_t t
JOIN personrole_t r ON r.id = t.id
LEFT JOIN person_t p ON p.id = r.person_id
LEFT JOIN identitycard_t c ON c.id = p.identitycard_id
WHERE t.id = ANY($1::bigint[])
UNION ALL
SELECT 'room', p.id, COALESCE(NULLIF(p.title_p, ''), NULLIF(p.number_p, ''))
FROM places_place p WHERE p.id = ANY($2::bigint[])
UNION ALL
SELECT 'study_group', g.id, NULLIF(g.title_p, '')
FROM epp_real_edu_group_t g WHERE g.id = ANY($3::bigint[])
UNION ALL
SELECT 'discipline', b.id, NULLIF(b.title_p, '')
FROM epp_reg_base_t b JOIN epp_reg_discipline_t d ON d.id = b.id
WHERE b.id = ANY($4::bigint[])
UNION ALL
SELECT 'academic_group', g.id, COALESCE(NULLIF(g.title_p, ''), NULLIF(g.shorttitle_p, ''))
FROM group_t g WHERE g.id = ANY($5::bigint[])
"""

# Чтение групп отдельного занятия по истории студента на дату занятия.
HISTORICAL_EVENT_GROUPS = """
WITH __EXCLUDED_STUDENTS_CTE__
SELECT DISTINCT h.grouplink_id AS group_id
FROM ttevent_t e
JOIN ttevent2realedugroup_t eg ON eg.event_id = e.id
JOIN epp_rgrp_row_t r ON r.group_id = eg.realedugroup_id
JOIN com_abs_history_element_t base ON base.owner_id = r.student_id
JOIN stud_prop_history_element_t h ON h.id = base.id
JOIN studentstatus_t status ON status.id = h.statuslink_id
LEFT JOIN excluded_stu ex ON ex.student_id = r.student_id
WHERE e.id = $1
  AND e.date_p = $2::date
  AND (r.removaldate_p IS NULL OR r.removaldate_p >= e.date_p)
  AND h.grouplink_id IS NOT NULL
  AND base.datefrom_p < (e.date_p + 1)::timestamp
  AND (base.dateto_p IS NULL OR base.dateto_p >= (e.date_p + 1)::timestamp)
  AND status.shorttitle_p IN ('а', 'аоб')
  AND (ex.exclude_date IS NULL OR ex.exclude_date > e.date_p)
ORDER BY h.grouplink_id
""".replace("__EXCLUDED_STUDENTS_CTE__", _EXCLUDED_STUDENTS_CTE)
