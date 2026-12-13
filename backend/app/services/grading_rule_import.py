"""Ограниченный импорт метаданных БРС через проверяемый read-only адаптер."""

from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.core.logging import get_logger
from app.models.grading_rules import GradingStudentSource
from app.models.journal import JournalStudent, Lesson, Offering
from app.repositories.grading_rules import CheckedRules, GradingRuleRepository
from app.source.tandem.grading_rules import GradingRuleSource, LocalRuleBinding, SourceStudent

logger = get_logger(__name__)


class GradingRuleImporter:
    """Проверка локального соответствия и получение реальных правил источника."""

    def __init__(self, session: AsyncSession, source: GradingRuleSource) -> None:
        """Принять общий локальный пул и ограниченный адаптер метаданных источника."""
        self._session = session
        self._source = source

    async def import_rules(
        self, offering_id: UUID, journal_guid: UUID, lesson_events: dict[UUID, UUID]
    ) -> CheckedRules:
        """Получить правила выбранного журнала с проверкой всех локальных связей."""
        offering = await self._session.scalar(
            select(Offering).where(Offering.id == offering_id).with_for_update()
        )
        if offering is None:
            raise ApiError(404, "not_found", "Дисциплина не найдена")
        lessons = set(
            (await self._session.scalars(select(Lesson.id).where(Lesson.offering_id == offering_id))).all()
        )
        if not set(lesson_events) <= lessons:
            raise ApiError(503, "brs_mapping_inconsistent", "Связано занятие другой дисциплины")
        binding = LocalRuleBinding(
            offering.id, offering.period_id, offering.curriculum_unit_id, offering.group_id, lesson_events
        )
        rules = await self._source.read(journal_guid, binding)
        student_ids = tuple(
            (
                await self._session.scalars(
                    select(JournalStudent.id)
                    .where(JournalStudent.group_id == offering.group_id)
                    .order_by(JournalStudent.id)
                    .limit(201)
                )
            ).all()
        )
        if len(student_ids) > 200:
            raise ApiError(503, "brs_mapping_limit", "Локальная группа превышает лимит ограниченного импорта")
        source_students: list[SourceStudent] = []
        for offset in range(0, len(student_ids), 100):
            source_students.extend(
                await self._source.read_students(rules, offering.group_id, student_ids[offset : offset + 100])
            )
        result = await GradingRuleRepository(self._session).save(offering, rules)
        await self._session.execute(
            delete(GradingStudentSource).where(GradingStudentSource.offering_id == offering_id)
        )
        self._session.add_all(
            GradingStudentSource(
                offering_id=offering_id,
                student_id=student.student_guid,
                source_student_guid=student.student_guid,
                source_journal_guid=rules.source_journal_guid,
                source_group_id=student.group_id,
                source_wpe_id=student.wpe_id,
                source_wpe_guid=student.wpe_guid,
            )
            for student in source_students
        )
        await self._session.flush()
        logger.info("brs_rules_imported", script_hash=rules.script_hash, revision=result.revision)
        return result
