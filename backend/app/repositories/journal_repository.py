"""Доступ к БД ЛКС (схема education). Реализация — T6–T10."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import cache
from typing import cast as type_cast
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, MetaData, String, Table, and_, cast, func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession, AsyncSessionTransaction
from sqlalchemy.orm import aliased

from app.core.config import settings
from app.core.deps import User
from app.core.errors import ApiError
from app.domain.rules import (
    COMMENT_REQUIRED_AFTER_HOURS,
    MIN_COMMENT_LENGTH,
    grade_etag,
    is_grade_in_scale,
    is_grade_lower,
    statement_is_locked,
    within_grade_edit_window,
)
from app.events.gradebook import mark_gradebook_updated
from app.events.outbox import publish
from app.events.types import GRADE_CREATED, GRADE_UPDATED, LESSON_CREATED
from app.integrations.access import AccessClient
from app.models.base import Base
from app.models.grading_scale import GradingScale
from app.models.journal import (
    AuditRecord,
    Grade,
    JournalStudent,
    Lesson,
    Offering,
)
from app.models.schedule_dictionary import ScheduleDiscipline, ScheduleGroup, ScheduleTeacher
from app.repositories.bulk_idempotency import reserve_bulk_request
from app.repositories.dictionary_read import dictionary_ids_by_guid
from app.repositories.journal_audit import snapshot_grade
from app.repositories.statement_state import (
    offering_statement_status,
    read_statement_status,
    require_writable_statement,
)
from app.schemas.common import Ref
from app.schemas.journal import BulkError, BulkResult, GradeBulkItem, OfferingResponse


@dataclass(frozen=True)
class OfferingReadScope:
    """Учебные группы и преподаватель, по которым разрешено чтение."""

    unrestricted: bool = False
    teacher_id: UUID | None = None
    group_ids: frozenset[str] = frozenset()
    offering_ids: frozenset[UUID] | None = None

    def predicate(
        self,
        *,
        group_id: str | None = None,
        teacher_id: UUID | None = None,
        period_id: UUID | None = None,
    ) -> ColumnElement[bool]:
        """Пересечь серверную область и ресурсные права с фильтрами запроса."""
        local = (
            true()
            if self.unrestricted
            else or_(Offering.teacher_id == self.teacher_id, Offering.group_id.in_(self.group_ids))
        )
        filters = [local]
        if self.offering_ids is not None:
            filters.append(Offering.id.in_(self.offering_ids))
        if group_id is not None:
            filters.append(Offering.group_id == group_id)
        if teacher_id is not None:
            filters.append(Offering.teacher_id == teacher_id)
        if period_id is not None:
            filters.append(Offering.period_id == period_id)
        return and_(*filters)


@dataclass(frozen=True)
class OfferingLessons:
    allowed: bool
    closed: bool
    lessons: list[Lesson]


@dataclass(frozen=True)
class LessonForUpdate:
    lesson: Lesson
    offering: Offering
    closed: bool
    statement_status: str | None = None


@cache
def _dictionary_model[Model: Base](model: type[Model], schema: str) -> type[Model]:
    if schema == "education":
        return model
    table = type_cast(Table, model.__table__).to_metadata(MetaData(), schema=schema)
    return aliased(model, table, adapt_on_names=True)


def _ref(record_id: UUID | str, name: str | None) -> Ref:
    identifier = str(record_id)
    return Ref(id=identifier, name=(name or "").strip() or identifier)


def _offering_closed() -> ColumnElement[bool]:
    return func.coalesce(offering_statement_status() != "draft", False)


class JournalRepository:
    def __init__(self, session: AsyncSession, access: AccessClient | None = None) -> None:
        self._session = session
        self._access = access

    async def list_offerings(
        self,
        scope: OfferingReadScope,
        *,
        group_id: str | None = None,
        teacher_id: UUID | None = None,
        period_id: UUID | None = None,
        limit: int,
        cursor: UUID | None,
    ) -> tuple[list[OfferingResponse], int]:
        """Прочитать доступные записи и дополнить их названиями из БД ЛКС."""
        if not scope.unrestricted and scope.teacher_id is None and not scope.group_ids:
            return [], 0

        group_model = _dictionary_model(ScheduleGroup, settings.dictionary_db_schema)
        discipline_model = _dictionary_model(ScheduleDiscipline, settings.dictionary_db_schema)
        teacher_model = _dictionary_model(ScheduleTeacher, settings.dictionary_db_schema)
        disciplines = dictionary_ids_by_guid(discipline_model.source_id, discipline_model.source_guid)
        teachers = dictionary_ids_by_guid(teacher_model.source_id, teacher_model.role_guid)
        discipline_guid = func.replace(cast(Offering.curriculum_unit_id, String), "-", "")
        teacher_guid = func.replace(cast(Offering.teacher_id, String), "-", "")
        statement = (
            select(Offering, group_model, discipline_model, teacher_model)
            .outerjoin(group_model, Offering.group_id == group_model.source_id)
            .outerjoin(disciplines, disciplines.c.guid == discipline_guid)
            .outerjoin(discipline_model, discipline_model.source_id == disciplines.c.source_id)
            .outerjoin(teachers, teachers.c.guid == teacher_guid)
            .outerjoin(teacher_model, teacher_model.source_id == teachers.c.source_id)
            .order_by(Offering.id)
        )
        predicate = scope.predicate(group_id=group_id, teacher_id=teacher_id, period_id=period_id)
        statement = statement.where(predicate)
        count = select(func.count()).select_from(Offering).where(predicate)
        total = (await self._session.execute(count)).scalar_one()
        if cursor is not None:
            statement = statement.where(Offering.id > cursor)
        statement = statement.limit(limit + 1)
        items = []
        for offering, group, discipline, teacher in await self._session.execute(statement):
            group_name = ((group.title or "").strip() or group.short_title) if group else None
            teacher_name = (
                " ".join(
                    part.strip()
                    for part in (teacher.last_name, teacher.first_name, teacher.middle_name)
                    if part and part.strip()
                )
                if teacher
                else None
            )
            item = OfferingResponse(
                id=offering.id,
                discipline=_ref(
                    discipline.source_id if discipline else offering.curriculum_unit_id,
                    discipline.title if discipline else None,
                ),
                group=_ref(offering.group_id, group_name),
                teacher=_ref(offering.teacher_id, teacher_name),
                period=_ref(offering.period_id, None),
            )
            if offering.grading_scale_id is not None:
                item.grading_scale_id = offering.grading_scale_id
            items.append(item)
        return items, total

    async def list_lessons(
        self,
        offering_id: UUID,
        scope: OfferingReadScope,
        *,
        date_from: date | None = None,
        date_to: date | None = None,
    ) -> OfferingLessons | None:
        """Проверить доступ к дисциплине и прочитать её занятия одним запросом."""
        allowed = scope.predicate()
        lesson_filters = [Lesson.offering_id == Offering.id, allowed]
        if date_from is not None:
            lesson_filters.append(Lesson.date >= date_from)
        if date_to is not None:
            lesson_filters.append(Lesson.date <= date_to)

        statement = (
            select(allowed, _offering_closed(), Lesson)
            .select_from(Offering)
            .outerjoin(Lesson, and_(*lesson_filters))
            .where(Offering.id == offering_id)
            .order_by(Lesson.date, Lesson.pair_number, Lesson.id)
        )

        rows = (await self._session.execute(statement)).all()
        if not rows:
            return None
        can_read, is_closed, _ = rows[0]
        return OfferingLessons(can_read, is_closed, [lesson for _, _, lesson in rows if lesson is not None])

    async def get_offering(self, offering_id: UUID, *, lock: bool) -> Offering | None:
        return await self._session.get(Offering, offering_id, with_for_update=lock, populate_existing=lock)

    async def get_lesson_for_update(self, lesson_id: UUID) -> LessonForUpdate | None:
        """Заблокировать занятие и дисциплину до завершения транзакции вызывающего кода."""
        # Совпадает с порядком блокировок записи посещаемости: дисциплина, затем занятие.
        offering_id = select(Lesson.offering_id).where(Lesson.id == lesson_id).scalar_subquery()
        offering = await self._session.scalar(
            select(Offering)
            .where(Offering.id == offering_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if offering is None:
            return None
        lesson = await self._session.scalar(
            select(Lesson)
            .where(Lesson.id == lesson_id, Lesson.offering_id == offering.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if lesson is None:
            return None
        # Отдельный запрос видит ведомость, зафиксированную во время ожидания блокировки.
        status = await self._read_statement_status(offering)
        return LessonForUpdate(lesson, offering, statement_is_locked(status), status)

    async def _read_statement_status(self, offering: Offering) -> str | None:
        return await read_statement_status(self._session, offering.id)

    async def require_open_offering(self, offering_id: UUID, *, closed_status: int = 409) -> None:
        offering = await self._session.scalar(
            select(Offering).where(Offering.id == offering_id).execution_options(populate_existing=True)
        )
        if offering is not None:
            require_writable_statement(
                await self._read_statement_status(offering), closed_status=closed_status
            )

    async def create_lesson(self, lesson: Lesson) -> None:
        """Проверить и добавить занятие в транзакции вызывающего кода."""
        offering = select(Offering.id).where(Offering.id == lesson.offering_id)
        # У T6 нет уникального ключа для дублей. Пишущие запросы ждут одну строку дисциплины.
        if await self._session.scalar(offering.with_for_update()) is None:
            raise ApiError(404, "not_found", "Дисциплина журнала не найдена")
        await self.require_open_offering(lesson.offering_id, closed_status=403)

        same_lesson = and_(Lesson.date == lesson.date, Lesson.pair_number == lesson.pair_number)
        if lesson.schedule_entry_external_id is not None:
            same_lesson = or_(
                same_lesson, Lesson.schedule_entry_external_id == lesson.schedule_entry_external_id
            )
        duplicate = select(Lesson.id).where(Lesson.offering_id == lesson.offering_id, same_lesson).limit(1)
        if await self._session.scalar(duplicate) is not None:
            raise ApiError(409, "duplicate_entry", "Занятие уже существует")

        self._session.add(lesson)
        await self._session.flush()
        await publish(
            self._session,
            LESSON_CREATED,
            str(lesson.id),
            {
                "lesson_id": str(lesson.id),
                "offering_id": str(lesson.offering_id),
                "date": lesson.date.isoformat(),
            },
        )

    def update_lesson(self, lesson: Lesson, changes: dict[str, str]) -> None:
        """Сохранить правки в транзакции, которая блокирует занятие."""
        for field, value in changes.items():
            setattr(lesson, field, value)

    def add_audit(self, audit: AuditRecord) -> None:
        self._session.add(audit)

    async def student_names(self, ids: set[UUID]) -> dict[UUID, str]:
        if not ids:
            return {}
        rows = await self._session.execute(
            select(JournalStudent.id, JournalStudent.name).where(JournalStudent.id.in_(ids))
        )
        names = {sid: name for sid, name in rows if name.strip()}
        if names.keys() != ids:
            raise ApiError(503, "student_directory_unavailable", "В справочнике отсутствуют имена студентов")
        return names

    async def list_grades(
        self,
        offering_id: UUID,
        *,
        user: User,
        student_id: UUID | None = None,
        lesson_id: UUID | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
    ) -> list[Grade]:
        """Получить активные оценки с фильтрами по занятию и его дате."""
        query = select(Grade).where(Grade.offering_id == offering_id, Grade.deleted_at.is_(None))
        roles = set(user.roles)
        if not roles & {"methodist", "admin"}:
            own = {user.id} if "student" in roles else set()
            if "parent" in roles:
                own.update(user.schedule_child_ids)
            visible = []
            for identifier in own:
                try:
                    visible.append(UUID(identifier))
                except ValueError:
                    continue
            group_scope = OfferingReadScope(
                teacher_id=UUID(user.id) if "teacher" in roles else None,
                group_ids=frozenset(user.schedule_group_ids) if "curator" in roles else frozenset(),
            )
            roster = (
                select(JournalStudent.id)
                .where(JournalStudent.group_id == Offering.group_id)
                .correlate(Offering)
            )
            query = query.join(Offering, Offering.id == Grade.offering_id).where(
                or_(
                    Grade.student_id.in_(visible), and_(group_scope.predicate(), Grade.student_id.in_(roster))
                )
            )
        if student_id is not None:
            query = query.where(Grade.student_id == student_id)
        if lesson_id is not None:
            query = query.where(Grade.lesson_id == lesson_id)
        if date_from is not None or date_to is not None:
            query = query.join(Lesson, Grade.lesson_id == Lesson.id)
            if date_from is not None:
                query = query.where(Lesson.date >= date_from)
            if date_to is not None:
                query = query.where(Lesson.date <= date_to)
        result = await self._session.scalars(query.order_by(Grade.created_at, Grade.id))
        return list(result.all())

    def transaction(self) -> AsyncSessionTransaction:
        """Начать общую транзакцию чтения, проверки и изменения оценки."""
        return self._session.begin()

    async def patch_grade(
        self,
        grade_id: UUID,
        actor_id: UUID,
        value: str,
        comment: str | None,
        if_match: str,
        actor_roles: tuple[str, ...],
        *,
        comment_provided: bool = True,
    ) -> Grade:
        """Изменить оценку с проверкой версии и записью аудита."""
        offering_id = await self._session.scalar(
            select(Grade.offering_id).where(Grade.id == grade_id, Grade.deleted_at.is_(None))
        )
        if offering_id is None:
            raise ApiError(404, "grade_not_found", "Оценка не найдена")
        offering = await self._session.scalar(
            select(Offering)
            .where(Offering.id == offering_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        grade = await self._session.scalar(
            select(Grade)
            .where(Grade.id == grade_id, Grade.offering_id == offering_id, Grade.deleted_at.is_(None))
            .with_for_update()
        )
        if offering is None or grade is None:
            raise ApiError(404, "grade_not_found", "Оценка не найдена")
        roles = set(actor_roles)
        if not (roles & {"methodist", "admin"}) and not (
            "teacher" in roles and actor_id == offering.teacher_id
        ):
            raise ApiError(403, "insufficient_scope", "Нет прав на дисциплину")
        current_etag = grade_etag(grade.id, grade.updated_at)
        if if_match != current_etag:
            raise ApiError(412, "precondition_failed", "Оценка была изменена", headers={"ETag": current_etag})
        status = await read_statement_status(self._session, offering_id)
        require_writable_statement(status)
        scale = (
            await self._session.get(GradingScale, offering.grading_scale_id)
            if offering.grading_scale_id
            else None
        )
        if scale is None:
            raise ApiError(503, "grading_scale_unavailable", "Шкала оценивания не настроена")
        if not is_grade_in_scale(value, scale.values):
            raise ApiError(422, "business_rule_violation", "Оценка не входит в шкалу")
        now = datetime.now(UTC)
        lesson_date = None
        if grade.lesson_id is not None:
            lesson = await self._session.get(Lesson, grade.lesson_id)
            if lesson is None or lesson.offering_id != offering_id:
                raise ApiError(503, "lesson_unavailable", "Занятие оценки недоступно")
            lesson_date = lesson.date
        if not within_grade_edit_window(grade.created_at, now, lesson_date):
            if not roles & {"methodist", "admin"}:
                raise ApiError(403, "edit_window_expired", "Правка доступна только методисту")
            if not (comment or "").strip():
                raise ApiError(422, "business_rule_violation", "Для поздней правки нужен комментарий")
        try:
            lowering = is_grade_lower(grade.value, value, scale.values, scale.pass_value)
        except ValueError as exc:
            raise ApiError(422, "business_rule_violation", "Не удалось определить порядок шкалы") from exc
        late = (now - grade.created_at).total_seconds() > COMMENT_REQUIRED_AFTER_HOURS * 3600
        if (lowering or late) and len((comment or "").strip()) < MIN_COMMENT_LENGTH:
            raise ApiError(422, "business_rule_violation", "Нужен комментарий не короче 10 символов")
        before = snapshot_grade(grade, group_id=offering.group_id)
        new_comment = comment if comment_provided else grade.comment
        # Версия должна измениться даже при совпадении времени с предыдущей правкой.
        next_version_time = max(now, grade.updated_at + timedelta(microseconds=1))
        grade.value, grade.comment, grade.updated_at = value, new_comment, next_version_time
        self._session.add(
            AuditRecord(
                id=uuid4(),
                entity="grade",
                entity_id=grade.id,
                action="updated",
                actor_id=actor_id,
                before=before,
                after=snapshot_grade(grade, group_id=offering.group_id),
                created_at=next_version_time,
            )
        )
        await publish(
            self._session,
            GRADE_UPDATED,
            str(grade.id),
            {
                "grade_id": str(grade.id),
                "before": before,
                "after": {"value": value, "comment": new_comment},
                "actor_id": str(actor_id),
            },
        )
        await mark_gradebook_updated(self._session, (grade.student_id,), "journal_grade")
        await self._session.flush()
        return grade

    async def delete_grade(
        self, grade_id: UUID, actor_id: UUID, actor_roles: tuple[str, ...], reason: str
    ) -> None:
        """Пометить оценку удалённой и сохранить причину и прежнее состояние."""
        offering_id = await self._session.scalar(
            select(Grade.offering_id).where(Grade.id == grade_id, Grade.deleted_at.is_(None))
        )
        if offering_id is None:
            raise ApiError(404, "grade_not_found", "Оценка не найдена")
        offering = await self._session.scalar(
            select(Offering)
            .where(Offering.id == offering_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        grade = await self._session.scalar(
            select(Grade)
            .where(Grade.id == grade_id, Grade.offering_id == offering_id, Grade.deleted_at.is_(None))
            .with_for_update()
        )
        if offering is None or grade is None:
            raise ApiError(404, "grade_not_found", "Оценка не найдена")
        roles = set(actor_roles)
        if not roles & {"methodist", "admin"} and not (
            "teacher" in roles and actor_id == offering.teacher_id
        ):
            raise ApiError(403, "insufficient_scope", "Нет прав на дисциплину")
        status = await read_statement_status(self._session, offering_id)
        require_writable_statement(status)
        now = datetime.now(UTC)
        lesson_date = None
        if grade.lesson_id is not None:
            lesson = await self._session.get(Lesson, grade.lesson_id)
            if lesson is None or lesson.offering_id != offering_id:
                raise ApiError(503, "lesson_unavailable", "Занятие оценки недоступно")
            lesson_date = lesson.date
        if not within_grade_edit_window(grade.created_at, now, lesson_date):
            if not roles & {"methodist", "admin"}:
                raise ApiError(403, "edit_window_expired", "Удаление доступно только методисту")
        before = snapshot_grade(grade, group_id=offering.group_id)
        grade.deleted_at = now
        grade.updated_at = max(now, grade.updated_at + timedelta(microseconds=1))
        self._session.add(
            AuditRecord(
                id=uuid4(),
                entity="grade",
                entity_id=grade.id,
                action="deleted",
                actor_id=actor_id,
                before=before,
                after={**snapshot_grade(grade, group_id=offering.group_id), "reason": reason},
                created_at=grade.updated_at,
            )
        )
        await publish(
            self._session,
            GRADE_UPDATED,
            str(grade.id),
            {
                "grade_id": str(grade.id),
                "before": before,
                "after": {"deleted_at": now.isoformat(), "reason": reason},
                "actor_id": str(actor_id),
            },
        )
        await mark_gradebook_updated(self._session, (grade.student_id,), "journal_grade")
        await self._session.flush()

    async def bulk_create_grades(
        self,
        offering_id: UUID,
        actor_id: UUID,
        key: UUID | None,
        request_hash: str,
        items: list[tuple[int, GradeBulkItem]],
        errors: list[BulkError],
        *,
        actor_roles: tuple[str, ...] = (),
    ) -> BulkResult:
        """Сохранить результат и допустимые оценки в одной транзакции."""
        async with self._session.begin():
            offering = await self._session.scalar(
                select(Offering)
                .where(Offering.id == offering_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if offering is None:
                raise ApiError(404, "offering_not_found", "Дисциплина не найдена")
            if not (
                set(actor_roles) & {"methodist", "admin"}
                or ("teacher" in actor_roles and actor_id == offering.teacher_id)
            ):
                raise ApiError(403, "insufficient_scope", "Нет прав на дисциплину")
            now = datetime.now(UTC)
            if self._access is not None:
                for kind, identifier in (("offering", str(offering.id)), ("group", offering.group_id)):
                    if not await self._access.has_access(str(actor_id), kind, identifier, "write"):
                        raise ApiError(403, "insufficient_scope", "Нет доступа к дисциплине или группе")
            latest_status = await read_statement_status(self._session, offering_id)
            require_writable_statement(latest_status)
            record = None
            if key is not None:
                record, reserved = await reserve_bulk_request(
                    self._session, key, actor_id, offering_id, "grades:bulk", request_hash, now
                )
                if not reserved:
                    return BulkResult.model_validate(record.result)
            scale = (
                await self._session.get(GradingScale, offering.grading_scale_id)
                if offering.grading_scale_id is not None
                else None
            )
            if scale is None:
                raise ApiError(503, "grading_scale_unavailable", "Шкала оценивания не настроена")
            students = {item.student_id for _, item in items}
            # Все писатели оценок блокируют offering до чтения и изменения строк.
            enrolled = set(
                await self._session.scalars(
                    select(JournalStudent.id)
                    .where(JournalStudent.id.in_(students), JournalStudent.group_id == offering.group_id)
                    .with_for_update(read=True)
                )
            )
            lesson_ids = {item.lesson_id for _, item in items if item.lesson_id is not None}
            lessons = (
                {
                    lesson.id: lesson
                    for lesson in await self._session.scalars(
                        select(Lesson).where(Lesson.offering_id == offering_id, Lesson.id.in_(lesson_ids))
                    )
                }
                if lesson_ids
                else {}
            )
            existing_rows = await self._session.scalars(
                select(Grade)
                .where(
                    Grade.offering_id == offering_id,
                    Grade.student_id.in_(students),
                    or_(Grade.lesson_id.in_(lesson_ids), Grade.lesson_id.is_(None)),
                    Grade.deleted_at.is_(None),
                )
                .with_for_update()
            )
            grades = {(g.student_id, g.lesson_id, g.grade_type): g for g in existing_rows}
            result = BulkResult(errors=errors)
            changed_students: set[UUID] = set()
            for index, item in items:
                if item.student_id not in enrolled:
                    result.errors.append(
                        BulkError(
                            index=index, code="student_not_enrolled", message="Студент не зачислен в группу"
                        )
                    )
                    continue
                if not is_grade_in_scale(item.value, scale.values):
                    result.errors.append(
                        BulkError(index=index, code="invalid_grade_value", message="Оценка не входит в шкалу")
                    )
                    continue
                lesson = None
                if item.lesson_id is not None:
                    lesson = lessons.get(item.lesson_id)
                    if lesson is None or lesson.offering_id != offering_id:
                        result.errors.append(
                            BulkError(
                                index=index,
                                code="invalid_lesson",
                                message="Занятие не относится к дисциплине",
                            )
                        )
                        continue
                grade_key = (item.student_id, item.lesson_id, item.grade_type)
                existing = grades.get(grade_key)
                if existing is not None:
                    if (existing.value, existing.weight, existing.comment) == (
                        item.value,
                        item.weight,
                        item.comment,
                    ):
                        result.skipped += 1
                        continue
                    if not within_grade_edit_window(
                        existing.created_at, now, lesson.date if lesson is not None else None
                    ):
                        if not set(actor_roles) & {"methodist", "admin"}:
                            result.errors.append(
                                BulkError(
                                    index=index,
                                    code="edit_window_expired",
                                    message="Правка доступна только методисту",
                                )
                            )
                            continue
                        if not (item.comment or "").strip():
                            result.errors.append(
                                BulkError(
                                    index=index,
                                    code="comment_required",
                                    message="Для поздней правки нужен комментарий",
                                )
                            )
                            continue
                    try:
                        lowering = is_grade_lower(existing.value, item.value, scale.values, scale.pass_value)
                    except ValueError:
                        result.errors.append(
                            BulkError(
                                index=index,
                                code="grade_order_unavailable",
                                message="Не удалось определить порядок значений шкалы",
                            )
                        )
                        continue
                    is_late = (
                        now - existing.created_at
                    ).total_seconds() > COMMENT_REQUIRED_AFTER_HOURS * 3600
                    if (lowering or is_late) and len((item.comment or "").strip()) < MIN_COMMENT_LENGTH:
                        result.errors.append(
                            BulkError(
                                index=index,
                                code="comment_required",
                                message="Нужен комментарий не короче 10 символов",
                            )
                        )
                        continue
                    before = snapshot_grade(existing, group_id=offering.group_id)
                    existing.value = item.value
                    existing.weight = item.weight
                    existing.comment = item.comment
                    # Массовая правка тоже меняет версию для последующих PATCH.
                    existing.updated_at = max(now, existing.updated_at + timedelta(microseconds=1))
                    self._session.add(
                        AuditRecord(
                            id=uuid4(),
                            entity="grade",
                            entity_id=existing.id,
                            action="updated",
                            actor_id=actor_id,
                            before=before,
                            after=snapshot_grade(existing, group_id=offering.group_id),
                            created_at=existing.updated_at,
                        )
                    )
                    await publish(
                        self._session,
                        GRADE_UPDATED,
                        str(existing.id),
                        {
                            "grade_id": str(existing.id),
                            "before": before,
                            "after": {
                                "value": item.value,
                                "weight": str(item.weight),
                                "comment": item.comment,
                            },
                            "actor_id": str(actor_id),
                        },
                    )
                    result.applied += 1
                    result.updated += 1
                    changed_students.add(item.student_id)
                    continue
                grade_id = uuid4()
                grade = Grade(
                    id=grade_id,
                    offering_id=offering_id,
                    lesson_id=item.lesson_id,
                    student_id=item.student_id,
                    value=item.value,
                    grade_type=item.grade_type,
                    weight=item.weight,
                    comment=item.comment,
                    created_by=actor_id,
                    created_at=now,
                    updated_at=now,
                )
                audit = AuditRecord(
                    id=uuid4(),
                    entity="grade",
                    entity_id=grade_id,
                    action="created",
                    actor_id=actor_id,
                    before=None,
                    after=snapshot_grade(grade, group_id=offering.group_id),
                    created_at=now,
                )
                self._session.add_all([grade, audit])
                await publish(
                    self._session,
                    GRADE_CREATED,
                    str(grade_id),
                    {
                        "grade_id": str(grade_id),
                        "student_id": str(item.student_id),
                        "value": item.value,
                    },
                )
                grades[grade_key] = grade
                result.applied += 1
                result.created += 1
                changed_students.add(item.student_id)
            result.errors.sort(key=lambda error: error.index)
            if record is not None:
                record.result = result.model_dump(mode="json")
            await mark_gradebook_updated(self._session, changed_students, "journal_grade")
            await self._session.flush()
            return result
