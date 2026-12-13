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
from app.integrations.strict_json import load_unique_json
from app.models.journal import JournalStudent
from app.schemas.statements import RATING_KINDS, SourceStatement, StatementKind, StatementRow
from app.source.tandem.client import TandemClient

# Один SELECT сохраняет согласованность шапки и строк на одном снимке источника.
STATEMENT_QUERY = """
SELECT d.guid_p, d.discriminator, d.number_p, d.formingdate_p, d.fixationdate_p, d.closedate_p,
       st.code_p AS source_status,
       EXISTS (SELECT 1 FROM sessiondocumentfixperson_t fp
               WHERE fp.sessiondocument_id=d.id
                 AND NULLIF(btrim(fp.signdata_p), '') IS NOT NULL) AS source_signature_confirmed,
       COALESCE((SELECT jsonb_agg(jsonb_build_object(
           'slot_id', s.id::text, 'student_id', s.cachedstudent_id::text,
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
WHERE d.guid_p=$1
LIMIT 2
"""


class StatementBinding(BaseModel):
    """Явно проверенные связи, которые пока нельзя однозначно вывести из схемы."""

    model_config = ConfigDict(extra="forbid")
    offering_id: UUID
    period_id: UUID
    version: int = Field(ge=1, strict=True)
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
        if len(records) != 1 or records[0]["discriminator"] != binding.discriminator:
            raise ApiError(
                503, "statement_mapping_unavailable", "Идентичность или вид источника неоднозначны"
            )
        record = records[0]
        slots = record["slots"]
        if isinstance(slots, str):
            slots = json.loads(slots)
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
                    final_points=float(Decimal(totals[0]) / binding.total_divisor)
                    if totals and totals[0] is not None
                    else None,
                    final_points_entered=bool(totals and totals[0] is not None),
                )
            )
        return SourceStatement(
            source_guid=source_guid,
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
