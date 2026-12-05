"""Доступ к БД ЛКС (схема education). Реализация — T6–T10."""

from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, AsyncSessionTransaction

from app.core.errors import ApiError
from app.domain.rules import (
    COMMENT_REQUIRED_AFTER_HOURS,
    MIN_COMMENT_LENGTH,
    grade_etag,
    is_grade_lower,
    within_edit_window,
)
from app.models.grading_scale import GradingScale
from app.models.journal import AuditRecord, BulkRequestRecord, Grade, Lesson, Offering, Statement
from app.schemas.journal import BulkError, BulkResult, GradeBulkItem


class JournalRepository:
    """Доступ к оценкам и другим данным журнала."""

    def __init__(self, session: AsyncSession) -> None:
        """Использовать сессию общего пула ЛКС."""
        self._session = session

    async def list_grades(
        self,
        offering_id: UUID,
        *,
        student_id: UUID | None = None,
        lesson_id: UUID | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
    ) -> list[Grade]:
        """Получить активные оценки с фильтрами по занятию и его дате."""
        query = select(Grade).where(Grade.offering_id == offering_id, Grade.deleted_at.is_(None))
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

    async def list_offerings(self, teacher_id: str) -> list[dict[str, Any]]:
        raise NotImplementedError("T7.1")

    async def list_lessons(self, offering_id: str) -> list[dict[str, Any]]:
        raise NotImplementedError("T7.2")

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
            select(Offering).where(Offering.id == offering_id).with_for_update()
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
        status = await self._session.scalar(
            select(Statement.status)
            .where(Statement.offering_id == offering_id, Statement.period_id == offering.period_id)
            .order_by(Statement.version.desc())
            .limit(1)
        )
        if status in {"closed", "signed"}:
            raise ApiError(403, "statement_closed", "Ведомость закрыта")
        scale = (
            await self._session.get(GradingScale, offering.grading_scale_id)
            if offering.grading_scale_id
            else None
        )
        if scale is None:
            raise ApiError(503, "grading_scale_unavailable", "Шкала оценивания не настроена")
        if value not in scale.values:
            raise ApiError(422, "business_rule_violation", "Оценка не входит в шкалу")
        now = datetime.now(UTC)
        if grade.lesson_id is not None:
            lesson = await self._session.get(Lesson, grade.lesson_id)
            if lesson is None or lesson.offering_id != offering_id:
                raise ApiError(503, "lesson_unavailable", "Занятие оценки недоступно")
            if not within_edit_window(lesson.date, now.date()):
                if "methodist" not in roles:
                    raise ApiError(403, "edit_window_expired", "Правка доступна только методисту")
                if len((comment or "").strip()) < MIN_COMMENT_LENGTH:
                    raise ApiError(422, "business_rule_violation", "Нужен комментарий не короче 10 символов")
        try:
            lowering = is_grade_lower(grade.value, value, scale.values, scale.pass_value)
        except ValueError as exc:
            raise ApiError(422, "business_rule_violation", "Не удалось определить порядок шкалы") from exc
        late = (now - grade.created_at).total_seconds() > COMMENT_REQUIRED_AFTER_HOURS * 3600
        if (lowering or late) and len((comment or "").strip()) < MIN_COMMENT_LENGTH:
            raise ApiError(422, "business_rule_violation", "Нужен комментарий не короче 10 символов")
        before = {"value": grade.value, "comment": grade.comment}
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
                after={"value": value, "comment": new_comment},
                created_at=now,
            )
        )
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
            select(Offering).where(Offering.id == offering_id).with_for_update()
        )
        grade = await self._session.scalar(
            select(Grade)
            .where(Grade.id == grade_id, Grade.offering_id == offering_id, Grade.deleted_at.is_(None))
            .with_for_update()
        )
        if offering is None or grade is None:
            raise ApiError(404, "grade_not_found", "Оценка не найдена")
        roles = set(actor_roles)
        if "methodist" not in roles and not ("teacher" in roles and actor_id == offering.teacher_id):
            raise ApiError(403, "insufficient_scope", "Нет прав на дисциплину")
        status = await self._session.scalar(
            select(Statement.status)
            .where(Statement.offering_id == offering_id, Statement.period_id == offering.period_id)
            .order_by(Statement.version.desc())
            .limit(1)
        )
        if status in {"closed", "signed"}:
            raise ApiError(403, "statement_closed", "Ведомость закрыта")
        now = datetime.now(UTC)
        if grade.lesson_id is not None:
            lesson = await self._session.get(Lesson, grade.lesson_id)
            if lesson is None or lesson.offering_id != offering_id:
                raise ApiError(503, "lesson_unavailable", "Занятие оценки недоступно")
            if not within_edit_window(lesson.date, now.date()):
                if "methodist" not in roles:
                    raise ApiError(403, "edit_window_expired", "Удаление доступно только методисту")
        before = {
            "offering_id": str(grade.offering_id),
            "student_id": str(grade.student_id),
            "lesson_id": str(grade.lesson_id) if grade.lesson_id else None,
            "value": grade.value,
            "grade_type": grade.grade_type,
            "weight": str(grade.weight),
            "comment": grade.comment,
            "deleted_at": None,
        }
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
                after={"deleted_at": now.isoformat(), "reason": reason},
                created_at=now,
            )
        )
        # TODO(T13.1): добавить grade.updated в transactional outbox той же транзакции.
        await self._session.flush()

    async def bulk_create_grades(
        self,
        offering_id: UUID,
        actor_id: UUID,
        key: UUID,
        request_hash: str,
        items: list[tuple[int, GradeBulkItem]],
        errors: list[BulkError],
        *,
        actor_roles: tuple[str, ...] = (),
    ) -> BulkResult:
        """Сохранить результат и допустимые оценки в одной транзакции."""
        now = datetime.now(UTC)
        async with self._session.begin():
            record_key = (
                BulkRequestRecord.key == key,
                BulkRequestRecord.actor_id == actor_id,
                BulkRequestRecord.offering_id == offering_id,
            )
            reservation = (
                insert(BulkRequestRecord)
                .values(
                    key=key,
                    actor_id=actor_id,
                    offering_id=offering_id,
                    request_hash=request_hash,
                    expires_at=now + timedelta(hours=24),
                    result=None,
                )
                .on_conflict_do_update(
                    index_elements=[
                        BulkRequestRecord.key,
                        BulkRequestRecord.actor_id,
                        BulkRequestRecord.offering_id,
                    ],
                    set_={
                        "request_hash": request_hash,
                        "expires_at": now + timedelta(hours=24),
                        "result": None,
                    },
                    where=BulkRequestRecord.expires_at <= now,
                )
                .returning(BulkRequestRecord.key)
            )
            reserved = await self._session.scalar(reservation)
            record = await self._session.scalar(
                select(BulkRequestRecord).where(*record_key).with_for_update()
            )
            if record is None:
                raise ApiError(503, "idempotency_unavailable", "Результат запроса недоступен")
            if reserved is None:
                if record.request_hash != request_hash:
                    raise ApiError(409, "idempotency_conflict", "Ключ уже использован для другого запроса")
                if record.result is None:
                    raise ApiError(503, "idempotency_unavailable", "Результат запроса недоступен")
                return BulkResult.model_validate(record.result)
            offering = await self._session.scalar(
                select(Offering).where(Offering.id == offering_id).with_for_update()
            )
            if offering is None:
                raise ApiError(404, "offering_not_found", "Дисциплина не найдена")
            latest_status = await self._session.scalar(
                select(Statement.status)
                .where(Statement.offering_id == offering_id, Statement.period_id == offering.period_id)
                .order_by(Statement.version.desc())
                .limit(1)
            )
            if latest_status in {"closed", "signed"}:
                raise ApiError(403, "statement_closed", "Ведомость закрыта")
            scale = (
                await self._session.get(GradingScale, offering.grading_scale_id)
                if offering.grading_scale_id is not None
                else None
            )
            if scale is None:
                raise ApiError(503, "grading_scale_unavailable", "Шкала оценивания не настроена")
            result = BulkResult(errors=errors)
            for index, item in items:
                if item.value not in scale.values:
                    result.errors.append(
                        BulkError(index=index, code="invalid_grade_value", message="Оценка не входит в шкалу")
                    )
                    continue
                lesson = None
                if item.lesson_id is not None:
                    lesson = await self._session.get(Lesson, item.lesson_id)
                    if lesson is None or lesson.offering_id != offering_id:
                        result.errors.append(
                            BulkError(
                                index=index,
                                code="invalid_lesson",
                                message="Занятие не относится к дисциплине",
                            )
                        )
                        continue
                existing = await self._session.scalar(
                    select(Grade)
                    .where(
                        Grade.offering_id == offering_id,
                        Grade.student_id == item.student_id,
                        Grade.lesson_id == item.lesson_id,
                        Grade.grade_type == item.grade_type,
                        Grade.deleted_at.is_(None),
                    )
                    .with_for_update()
                )
                if existing is not None:
                    if (existing.value, existing.weight, existing.comment) == (
                        item.value,
                        item.weight,
                        item.comment,
                    ):
                        result.skipped += 1
                        continue
                    if lesson is not None and not within_edit_window(lesson.date, now.date()):
                        if "methodist" not in actor_roles:
                            result.errors.append(
                                BulkError(
                                    index=index,
                                    code="edit_window_expired",
                                    message="Правка доступна только методисту",
                                )
                            )
                            continue
                        if len((item.comment or "").strip()) < MIN_COMMENT_LENGTH:
                            result.errors.append(
                                BulkError(
                                    index=index,
                                    code="comment_required",
                                    message="Нужен комментарий не короче 10 символов",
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
                    before = {
                        "value": existing.value,
                        "weight": str(existing.weight),
                        "comment": existing.comment,
                    }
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
                            after={"value": item.value, "weight": str(item.weight), "comment": item.comment},
                            created_at=now,
                        )
                    )
                    await self._session.flush()
                    result.applied += 1
                    result.updated += 1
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
                    after={
                        "value": item.value,
                        "grade_type": item.grade_type,
                        "student_id": str(item.student_id),
                        "offering_id": str(offering_id),
                        "lesson_id": str(item.lesson_id) if item.lesson_id else None,
                        "weight": str(item.weight),
                        "comment": item.comment,
                    },
                    created_at=now,
                )
                try:
                    async with self._session.begin_nested():
                        self._session.add_all([grade, audit])
                        await self._session.flush()
                except IntegrityError as exc:
                    original = exc.orig
                    constraint = getattr(original, "constraint_name", None) or getattr(
                        getattr(original, "__cause__", None), "constraint_name", None
                    )
                    if getattr(original, "sqlstate", None) != "23505" or constraint not in {
                        "uq_grade_with_lesson",
                        "uq_grade_without_lesson",
                    }:
                        raise
                    result.errors.append(
                        BulkError(
                            index=index,
                            code="duplicate_entry",
                            message="Оценка уже существует или данные нарушают ограничения",
                        )
                    )
                    continue
                result.applied += 1
                result.created += 1
            result.errors.sort(key=lambda error: error.index)
            record.result = result.model_dump(mode="json")
            await self._session.flush()
            return result
