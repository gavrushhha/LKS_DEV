"""Чтение электронной ведомости Тандема по проверенным внешним привязкам."""

import asyncio
import json
import re
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.domain.statement_identity import statement_identity_digest
from app.integrations.strict_json import load_unique_json
from app.models.journal import JournalStudent
from app.schemas.statements import (
    RATING_KINDS,
    SourceStatement,
    StatementKind,
    StatementMasterVersion,
    StatementRow,
)
from app.source.tandem.client import TandemClient

# Один SELECT сохраняет согласованность шапки и строк на одном снимке источника.
STATEMENT_QUERY = """
SELECT d.guid_p, d.discriminator, d.number_p, d.formingdate_p, d.fixationdate_p, d.closedate_p,
       st.code_p AS source_status, reason.code_p AS reason_code, reason.guid_p AS reason_guid,
       EXISTS (SELECT 1 FROM sessiondocumentfixperson_t fp
               WHERE fp.sessiondocument_id=d.id
                 AND NULLIF(btrim(fp.signdata_p), '') IS NOT NULL) AS source_signature_confirmed,
       COALESCE((SELECT jsonb_agg(jsonb_build_object(
           'slot_id', s.id::text, 'student_id', s.cachedstudent_id::text,
           'identity_paths', (SELECT jsonb_agg(DISTINCT jsonb_build_object(
               'student_id', w.student_id::text, 'student_guid', pr.guid_p,
               'wpe_id', w.id::text, 'wpe_guid', w.guid_p,
               'journal_guid', j.guid_p, 'period_guid', yp.guid_p,
               'academic_group_id', ag.id::text, 'academic_group_guid', ag.guid_p,
               'history_confirmed', CASE WHEN d.formingdate_p IS NULL THEN NULL ELSE
                 EXISTS (SELECT 1 FROM com_abs_history_element_t h
                         JOIN stud_prop_history_element_t ph ON ph.id=h.id
                         WHERE h.owner_id=w.student_id AND ph.grouplink_id=ag.id
                           AND h.datefrom_p <= d.formingdate_p::date::timestamp
                           AND (h.dateto_p IS NULL OR h.dateto_p >= d.formingdate_p::date::timestamp))
                 AND EXISTS (SELECT 1 FROM com_abs_history_element_t h
                         JOIN stud_prop_history_element_t ph ON ph.id=h.id
                         WHERE h.owner_id=w.student_id AND ph.grouplink_id=ag.id
                           AND h.datefrom_p < (d.formingdate_p::date+1)::timestamp
                           AND (h.dateto_p IS NULL OR h.dateto_p >= (d.formingdate_p::date+1)::timestamp))
                 AND NOT EXISTS (SELECT 1 FROM com_abs_history_element_t h
                         JOIN stud_prop_history_element_t ph ON ph.id=h.id
                         WHERE h.owner_id=w.student_id AND ph.grouplink_id IS DISTINCT FROM ag.id
                           AND h.datefrom_p < (d.formingdate_p::date+1)::timestamp
                           AND (h.dateto_p IS NULL OR h.dateto_p >= d.formingdate_p::date::timestamp))
               END))
             FROM epp_student_wpe_part_t wp
             JOIN epp_student_wpe_t w ON w.id=wp.studentwpe_id
             JOIN personrole_t pr ON pr.id=w.student_id
             JOIN epp_year_part_t yp ON yp.year_id=w.year_id AND yp.part_id=w.part_id
             JOIN tr_journal j ON j.registryelementpart_id=w.registryelementpart_id AND j.yearpart_id=yp.id
             JOIN tr_journal_group g ON g.journal_id=j.id
             JOIN eppedugroupcache_t ec ON ec.realedugroup_id=g.group_id
             JOIN group_t ag ON ag.id=ec.group_id
             WHERE wp.id=s.studentwpecaction_id AND EXISTS
               (SELECT 1 FROM tr_journal_group_student gs
                WHERE gs.group_id=g.id AND gs.studentwpe_id=w.id)),
           'ratings', (SELECT jsonb_agg(jsonb_build_object(
               'part_number', r.partnumber_p, 'rating', r.fixedcurrentratingaslong_p::text,
               'admitted', r.allowed_p)) FROM session_slot_rating_data_t r WHERE r.slot_id=s.id),
           'marks', (SELECT jsonb_agg(jsonb_build_object(
               'value_id', m.cachedmarkvalue_id::text,
               'final_points', (SELECT jsonb_agg(mr.scoredpointsaslong_p::text)
                         FROM session_mark_rating_data_t mr WHERE mr.mark_id=m.id)))
               FROM session_mark_t m WHERE m.slot_id=s.id)) ORDER BY s.id)
           FROM session_doc_slot_t s WHERE s.document_id=d.id), '[]'::jsonb) AS slots
FROM session_doc_t d
JOIN sessiondocumentstatus_t st ON st.id=d.documentstatus_id
LEFT JOIN session_doc_simple_t simple ON simple.id=d.id
LEFT JOIN sessionssimpledocumentreason_t reason ON reason.id=simple.reason_id
WHERE d.guid_p=$1
LIMIT 2
"""


class StatementSlotIdentity(BaseModel):
    """Проверенная конечная идентичность слота без подмены численного ID GUID."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    wpe_id: str = Field(pattern=r"^[1-9][0-9]*$")
    wpe_guid: UUID
    academic_group_guid: UUID


class StatementSourcePath(StatementSlotIdentity):
    """Один фактический путь через членство и cache академической группы."""

    student_id: str = Field(pattern=r"^[1-9][0-9]*$")
    student_guid: UUID
    journal_guid: UUID
    period_guid: UUID
    academic_group_id: str = Field(pattern=r"^[1-9][0-9]*$")
    history_confirmed: bool | None = Field(default=None, strict=True)


class StatementBinding(BaseModel):
    """Явно проверенные связи, которые пока нельзя однозначно вывести из схемы."""

    model_config = ConfigDict(extra="forbid")
    source_journal_guid: UUID
    source_period_guid: UUID
    source_slots: dict[str, StatementSlotIdentity]
    offering_id: UUID
    period_id: UUID
    version: StatementMasterVersion
    kind: StatementKind
    discriminator: int = Field(strict=True)
    discipline: str
    period: str
    student_ids: dict[str, UUID]
    student_groups: dict[str, str]
    source_utc_offset_minutes: int = Field(ge=-840, le=840, strict=True)
    mark_values: dict[str, str]
    rating_part_number: int = Field(strict=True)
    rating_divisor: Decimal = Field(gt=0)
    total_divisor: Decimal = Field(gt=0)

    @field_validator("rating_divisor", "total_divisor", mode="before")
    @classmethod
    def validate_divisor(cls, value: object) -> object:
        """Принять положительное конечное число или десятичную строку без coercion bool."""
        if type(value) not in {int, float, str}:
            raise ValueError("Делитель должен быть десятичным числом")
        if isinstance(value, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value) is None:
            raise ValueError("Делитель должен быть обычной десятичной строкой")
        return value


def _timestamp(value: date | datetime | None, utc_offset_minutes: int) -> datetime | None:
    if value is None:
        return None
    source_zone = timezone(timedelta(minutes=utc_offset_minutes))
    if isinstance(value, datetime):
        return (value.replace(tzinfo=source_zone) if value.tzinfo is None else value).astimezone(UTC)
    return datetime.combine(value, datetime.min.time(), source_zone).astimezone(UTC)


class TandemStatementSource:
    """Адаптер реальных структур без угадывания offering, версии и вида пересдачи."""

    def __init__(self, client: TandemClient, bindings_file: str | None) -> None:
        """Принять общий read-only клиент и путь к проверенной карте источника."""
        self._client, self._bindings_file = client, bindings_file

    async def get(self, source_guid: UUID, *, session: AsyncSession) -> SourceStatement:
        """Прочитать и проверить шапку, строки и сохранённые результаты источника."""
        try:
            return await self._get(source_guid, session)
        except (ValidationError, InvalidOperation, KeyError, TypeError, ValueError) as exc:
            raise ApiError(503, "statement_source_invalid", "Данные ведомости источника некорректны") from exc

    async def _get(self, source_guid: UUID, session: AsyncSession) -> SourceStatement:
        if not self._bindings_file:
            raise ApiError(503, "statement_mapping_unavailable", "Привязки ведомостей источника не настроены")
        try:
            raw = load_unique_json(
                await asyncio.to_thread(Path(self._bindings_file).read_text, encoding="utf-8-sig")
            )
            binding = StatementBinding.model_validate(raw[str(source_guid)])
        except (OSError, ValueError, KeyError, TypeError, ValidationError) as exc:
            raise ApiError(
                503, "statement_mapping_unavailable", "Нет проверенной привязки ведомости"
            ) from exc
        try:
            await self._client.connect()
            records = await self._client.fetch(STATEMENT_QUERY, str(source_guid))
        except Exception as exc:
            raise ApiError(503, "statement_source_unavailable", "Источник ведомостей недоступен") from exc
        if not records:
            raise ApiError(404, "statement_not_found", "Ведомость источника не найдена")
        if (
            binding.discriminator not in {664, 3243, 1188, 536, 3472}
            or len(records) != 1
            or records[0]["discriminator"] != binding.discriminator
        ):
            raise ApiError(
                503, "statement_mapping_unavailable", "Идентичность или вид источника неоднозначны"
            )
        record = records[0]
        if (binding.discriminator == 664 and binding.kind != "regular") or (
            binding.discriminator == 1188 and binding.kind != "exam_sheet"
        ):
            raise ApiError(503, "statement_mapping_unavailable", "Вид противоречит подтипу источника")
        reasons = {
            ("8", "e2c3ed1b-bddf-47a3-b1fe-cf4c461cd7fb"): "retake_2",
            ("2", "5ae42dbe-c6ef-4927-b458-5395ba44dd04"): "academic_difference",
        }
        reason_kind = reasons.get((str(record.get("reason_code")), str(record.get("reason_guid"))))
        if binding.discriminator in {536, 3472} and reason_kind and binding.kind != reason_kind:
            raise ApiError(503, "statement_mapping_unavailable", "Вид противоречит явной причине документа")
        slots = record["slots"]
        if isinstance(slots, str):
            slots = json.loads(slots)
        if set(binding.source_slots) != {slot["slot_id"] for slot in slots}:
            raise ApiError(503, "statement_mapping_unavailable", "Состав слотов карты изменился")
        rows = []
        students = {
            student.id: student
            for student in await session.scalars(
                select(JournalStudent).where(JournalStudent.id.in_(tuple(binding.student_ids.values())))
            )
        }
        for slot in slots:
            student_id = binding.student_ids.get(slot["student_id"])
            student = students.get(student_id) if student_id else None
            group_id = binding.student_groups.get(slot["student_id"])
            if student is None or not group_id:
                raise ApiError(503, "statement_mapping_unavailable", "Студент источника не связан с ЛКС")
            identity = binding.source_slots[slot["slot_id"]]
            paths = [StatementSourcePath.model_validate(path) for path in slot.get("identity_paths") or []]
            if record["formingdate_p"] is not None:
                paths = [path for path in paths if path.history_confirmed is True]
            expected = StatementSourcePath(
                **identity.model_dump(),
                student_id=slot["student_id"],
                student_guid=student.id,
                journal_guid=binding.source_journal_guid,
                period_guid=binding.source_period_guid,
                academic_group_id=group_id,
            )
            if (
                not paths
                or any(
                    path.model_dump(exclude={"history_confirmed"})
                    != expected.model_dump(exclude={"history_confirmed"})
                    for path in paths
                )
                or (record["formingdate_p"] is None and student.group_id != group_id)
            ):
                raise ApiError(
                    503, "statement_mapping_unavailable", "Путь слота, студента или группы не подтверждён"
                )
            ratings = [r for r in slot["ratings"] or [] if r["part_number"] == binding.rating_part_number]
            marks = slot["marks"] or []
            if len(ratings) > 1 or len(marks) > 1:
                raise ApiError(503, "statement_mapping_unavailable", "Результат строки неоднозначен")
            rating = ratings[0] if ratings else None
            mark = marks[0] if marks else None
            totals = (mark.get("final_points", mark.get("totals")) or []) if mark else []
            if len(totals) > 1 or (mark and mark["value_id"] not in binding.mark_values):
                raise ApiError(503, "statement_mapping_unavailable", "Шкала или итог строки не привязаны")
            rows.append(
                StatementRow(
                    source_slot_id=slot["slot_id"],
                    student_id=student.id,
                    student_name=student.name,
                    group_id=group_id,
                    current_rating=(
                        str(Decimal(rating["rating"]) / binding.rating_divisor)
                        if binding.kind in RATING_KINDS and rating and rating["rating"] is not None
                        else None
                    ),
                    admitted=rating["admitted"] if rating else None,
                    final_mark=binding.mark_values[mark["value_id"]] if mark else None,
                    total=None,
                    unobserved_fields=frozenset(
                        {"total", "final_points_entered", "calculation_state", "calculation_points"}
                    ),
                    final_points=float(Decimal(totals[0]) / binding.total_divisor)
                    if totals and totals[0] is not None
                    else None,
                    final_points_entered=bool(totals and totals[0] is not None),
                )
            )
        return SourceStatement(
            source_guid=source_guid,
            source_identity_hash=statement_identity_digest(
                source_guid,
                binding.version,
                binding.source_journal_guid,
                binding.source_period_guid,
                {
                    slot["slot_id"]: (
                        binding.student_ids[slot["student_id"]],
                        binding.student_groups[slot["student_id"]],
                        binding.source_slots[slot["slot_id"]].wpe_id,
                        binding.source_slots[slot["slot_id"]].wpe_guid,
                    )
                    for slot in slots
                },
            ),
            unobserved_fields=frozenset({"template_id"}),
            offering_id=binding.offering_id,
            period_id=binding.period_id,
            version=binding.version,
            kind=binding.kind,
            source_status=record["source_status"],
            number=record["number_p"],
            source_signature_confirmed=record.get("source_signature_confirmed", False),
            discipline=binding.discipline,
            period=binding.period,
            rows=rows,
            formed_at=_timestamp(record["formingdate_p"], binding.source_utc_offset_minutes),
            fixed_at=_timestamp(record["fixationdate_p"], binding.source_utc_offset_minutes),
            closed_at=_timestamp(record["closedate_p"], binding.source_utc_offset_minutes),
        )
