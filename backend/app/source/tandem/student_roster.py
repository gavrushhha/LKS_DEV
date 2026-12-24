"""Полный снимок текущих академических групп из Тандема."""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from app.core.config import settings
from app.source.tandem.client import TandemClient

_ROSTER_SQL = """
WITH history AS (
    SELECT b.owner_id, h.id, h.grouplink_id, h.statuslink_id,
           h.lastname_p, h.firstname_p, h.middlename_p
    FROM public.com_abs_history_element_t b
    JOIN public.stud_prop_history_element_t h ON h.id = b.id
    WHERE b.datefrom_p < CURRENT_DATE + 1
      AND (b.dateto_p IS NULL OR b.dateto_p >= CURRENT_DATE + 1)
), exclusions AS (
    SELECT a.entity_id, max(x.d) AS excluded
    FROM (
        SELECT id, date_p::date AS d FROM public.excludestuextract_t
        UNION ALL
        SELECT id, excludedate_p::date FROM public.excludestulistextract_t
    ) x
    JOIN public.abstractstudentextract_t a USING (id)
    WHERE a.committed_p IS TRUE AND x.d <= CURRENT_DATE
    GROUP BY a.entity_id
), restorations AS (
    SELECT a.entity_id, max(r.restorationdate_p::date) AS restored
    FROM public.restorationstuextract_t r
    JOIN public.abstractstudentextract_t a USING (id)
    WHERE a.committed_p IS TRUE AND r.restorationdate_p::date <= CURRENT_DATE
    GROUP BY a.entity_id
), membership AS (
SELECT st.id AS source_id, role.guid_p AS student_id, st.group_id,
       h.id IS NOT NULL AND h.statuslink_id = st.status_id
           AND h.grouplink_id IS NOT DISTINCT FROM st.group_id
           AND st.archival_p IS NOT NULL AND status.shorttitle_p IS NOT NULL
           AND (st.group_id IS NULL OR g.archival_p IS NOT NULL) AS consistent,
       NOT st.archival_p AND NOT g.archival_p
           AND ((status.shorttitle_p = 'а' AND status.active_p IS TRUE)
                OR (status.shorttitle_p = 'аоб' AND $2::boolean))
           AND (ex.excluded IS NULL OR res.restored > ex.excluded) AS enrolled,
       nullif(trim(h.lastname_p), '') || ' ' || nullif(trim(h.firstname_p), '')
           || coalesce(' ' || nullif(trim(h.middlename_p), ''), '') AS full_name
FROM public.student_t st
LEFT JOIN public.personrole_t role ON role.id = st.id
LEFT JOIN public.studentstatus_t status ON status.id = st.status_id
LEFT JOIN public.group_t g ON g.id = st.group_id
LEFT JOIN history h ON h.owner_id = st.id
LEFT JOIN exclusions ex ON ex.entity_id = st.id
LEFT JOIN restorations res ON res.entity_id = st.id
)
SELECT source_id, student_id, group_id, consistent, enrolled,
       CASE WHEN enrolled THEN full_name END AS name
FROM membership
LIMIT $1
"""


@dataclass(frozen=True, repr=False)
class RosterEntry:
    """Текущая связь студенческой роли с группой либо подтверждение её прекращения."""

    source_id: int
    group_id: str | None
    name: str | None


class InvalidRoster(ValueError):
    """Неполный или противоречивый снимок состава групп."""


def _decode(rows: list[dict[str, Any]]) -> dict[UUID, RosterEntry]:
    result: dict[UUID, RosterEntry] = {}
    seen: set[int] = set()
    for row in rows:
        source_id = row["source_id"]
        try:
            student_id = UUID(str(row["student_id"]))
        except ValueError:
            raise InvalidRoster from None
        if (
            not row["consistent"]
            or not student_id.int
            or student_id in result
            or source_id <= 0
            or source_id in seen
        ):
            raise InvalidRoster
        seen.add(source_id)
        if row["enrolled"]:
            if not row["name"] or not row["group_id"] or row["group_id"] < 0:
                raise InvalidRoster
            result[student_id] = RosterEntry(source_id, str(row["group_id"]), row["name"])
        else:
            result[student_id] = RosterEntry(source_id, None, None)
    return result


async def read_roster(client: TandemClient) -> dict[UUID, RosterEntry]:
    """Сверить полноту снимка и прочитать ровно одну строку на студенческую роль."""
    if not settings.student_roster_academic_leave:
        raise InvalidRoster
    await client.connect()
    async with client.read_snapshot() as snapshot:
        count = (await snapshot.fetch("SELECT count(*) AS n FROM public.student_t"))[0]["n"]
        if not 0 < count <= settings.dictionary_max_records:
            raise InvalidRoster
        rows = await snapshot.fetch(
            _ROSTER_SQL, count + 1, settings.student_roster_academic_leave == "include"
        )
        if len(rows) != count:
            raise InvalidRoster
    return _decode(rows)
