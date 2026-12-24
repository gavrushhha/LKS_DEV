"""Сценарии работы с журналом и правила доступа."""

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from uuid import UUID

from pydantic import ValidationError

from app.core.config import settings
from app.core.deps import User, grade_actor_id
from app.core.errors import ApiError
from app.domain.rules import grade_etag, within_edit_window
from app.models.journal import AuditRecord, Grade, Lesson
from app.repositories.journal_audit import snapshot_lesson
from app.repositories.journal_repository import JournalRepository, OfferingReadScope
from app.repositories.statement_state import require_writable_statement
from app.schemas.common import PageMeta, Ref
from app.schemas.journal import (
    BulkError,
    BulkResult,
    GradeBulkItem,
    GradeBulkRequest,
    GradePatchRequest,
    GradeResponse,
    LessonCreate,
    LessonFields,
    LessonPatch,
    LessonResponse,
    OfferingList,
)
from app.services.journal_access import JournalAccess, JournalResource
from app.services.schedule_service import ScheduleService


class LessonPreconditionFailed(ApiError):
    def __init__(self, etag: str) -> None:
        super().__init__(412, "precondition_failed", "Занятие изменено другим запросом")
        self.etag = etag


def _user_id(user: User) -> UUID | None:
    try:
        return UUID(user.id)
    except ValueError:
        return None


def _audit_actor_id(user: User) -> UUID:
    actor_id = _user_id(user)
    if actor_id is not None:
        return actor_id
    if settings.app_env == "dev" and (user.id, user.login) == ("dev", "dev"):
        return UUID(int=0)
    raise ApiError(403, "insufficient_scope", "Не удалось определить автора изменения")


def _lesson_response(lesson: Lesson, *, closed: bool) -> LessonResponse:
    fields = LessonFields.model_validate(lesson, from_attributes=True)
    return LessonResponse(**fields.model_dump(), closed=closed)


async def check_scheduled_lesson(
    schedule: ScheduleService | None, entry_id: str, group_id: str, data: LessonCreate
) -> None:
    if data.extra or not 1 <= len(entry_id) <= 64 or "\x00" in entry_id:
        raise ApiError(422, "business_rule_violation", "Некорректная ссылка на пару расписания")
    if schedule is None:
        raise ApiError(503, "schedule_source_unavailable", "Источник расписания недоступен")

    # Область берётся из дисциплины. Источник подставит нужную группу и для поточной пары.
    scope = User(id="", login="", roles=("curator",), schedule_group_ids=(group_id,))
    try:
        result = await schedule.read_entry(entry_id, user=scope)
    except ConnectionError as exc:
        raise ApiError(503, "schedule_source_unavailable", "Источник расписания недоступен") from exc
    except ApiError as exc:
        if exc.status_code != 403 or exc.code != "insufficient_scope":
            raise
        raise ApiError(422, "business_rule_violation", "Пара относится к другой группе") from exc

    if not any(
        entry.id == entry_id
        and not entry.is_cancelled
        and entry.group is not None
        and entry.group.id == group_id
        and entry.date == data.date
        and entry.pair_number == data.pair_number
        for entry in result.schedule.items
    ):
        raise ApiError(422, "business_rule_violation", "Пара не найдена или не совпадает с занятием")


def offering_read_scope(user: User) -> OfferingReadScope:
    """Определить область чтения из серверного контекста пользователя."""
    roles = set(user.roles)
    if roles & {"methodist", "admin"}:
        return OfferingReadScope(unrestricted=True)
    if not roles & {"teacher", "student", "curator", "parent"}:
        raise ApiError(403, "insufficient_scope", "Нет доступа к журналу")

    groups = set(user.schedule_group_ids) if roles & {"student", "curator"} else set()
    if "parent" in roles and user.schedule_child_ids:
        groups.update(user.journal_child_group_ids)

    teacher_id = _user_id(user) if "teacher" in roles else None
    return OfferingReadScope(teacher_id=teacher_id, group_ids=frozenset(groups))


def _grade_response(grade: Grade, name: str) -> GradeResponse:
    """Преобразовать оценку и имя студента в ответ API."""
    return GradeResponse(
        id=grade.id,
        offering_id=grade.offering_id,
        lesson_id=grade.lesson_id,
        student=Ref(id=str(grade.student_id), name=name),
        value=grade.value,
        grade_type=grade.grade_type,
        weight=float(grade.weight),
        comment=grade.comment,
        created_at=grade.created_at,
        updated_at=grade.updated_at,
        etag=grade_etag(grade.id, grade.updated_at),
    )


class JournalService:
    """Операции журнала с локальными и ресурсными проверками."""

    def __init__(self, repository: JournalRepository, access: JournalAccess | None = None) -> None:
        """Принять репозиторий и серверную авторизацию."""
        self._repository = repository
        self._access = access

    async def list_offerings(
        self,
        user: User,
        *,
        group_id: str | None,
        teacher_id: UUID | None,
        period_id: UUID | None,
        limit: int,
        cursor: UUID | None,
    ) -> OfferingList:
        """Получить страницу разрешённых дисциплин с корректным общим количеством."""
        scope = offering_read_scope(user)
        if self._access is not None:
            scope = await self._access.read_scope(
                user, scope, group_id=group_id, teacher_id=teacher_id, period_id=period_id
            )
        items, total = await self._repository.list_offerings(
            scope,
            group_id=group_id,
            teacher_id=teacher_id,
            period_id=period_id,
            limit=limit,
            cursor=cursor,
        )
        next_cursor = str(items[limit - 1].id) if len(items) > limit else None
        return OfferingList(
            items=items[:limit], meta=PageMeta(next_cursor=next_cursor, total=total, limit=limit)
        )

    async def list_lessons(
        self, user: User, offering_id: UUID, *, date_from: date | None, date_to: date | None
    ) -> list[LessonResponse]:
        """Прочитать занятия дисциплины после серверной проверки прав."""
        scope = offering_read_scope(user)
        if self._access is not None:
            await self._access.require(user, offering_id, "read")
        if date_from is not None and date_to is not None and date_from > date_to:
            raise ApiError(400, "validation_error", "Дата начала позже даты окончания")

        result = await self._repository.list_lessons(offering_id, scope, date_from=date_from, date_to=date_to)
        if result is None:
            raise ApiError(404, "not_found", "Дисциплина журнала не найдена")
        if not result.allowed:
            raise ApiError(403, "insufficient_scope", "Нет доступа к дисциплине журнала")

        return [_lesson_response(lesson, closed=result.closed) for lesson in result.lessons]

    async def require_writable_group(self, user: User, offering_id: UUID, *, lock: bool) -> str:
        """Подтвердить доступ к дисциплине и вернуть её группу."""
        is_methodist = bool(set(user.roles) & {"methodist", "admin"})
        if not is_methodist and "teacher" not in user.roles:
            raise ApiError(403, "insufficient_scope", "Нет прав на создание занятия")
        offering = await self._repository.get_offering(offering_id, lock=lock)
        if offering is None:
            raise ApiError(404, "not_found", "Дисциплина журнала не найдена")
        if not is_methodist and not await self._repository.is_assigned(offering, _user_id(user)):
            raise ApiError(403, "insufficient_scope", "Нет доступа к дисциплине журнала")
        if self._access is not None:
            await self._access.require_resource(
                user, JournalResource(offering.id, offering.teacher_id, offering.group_id), "write"
            )
        await self._repository.require_open_offering(offering_id, closed_status=403)
        return offering.group_id

    async def create_lesson(
        self, user: User, offering_id: UUID, data: LessonCreate, checked_group: str | None
    ) -> LessonResponse:
        """Создать занятие с проверкой группы, расписания и прав автора."""
        group_id = await self.require_writable_group(user, offering_id, lock=True)
        entry_id = data.schedule_entry_external_id
        if entry_id is not None and group_id != checked_group:
            raise ApiError(422, "business_rule_violation", "Группа дисциплины изменилась")
        comment = (data.comment or "").strip()
        if entry_id is None and not comment:
            raise ApiError(422, "business_rule_violation", "Для занятия вне расписания требуется обоснование")

        actor_id = _audit_actor_id(user)
        lesson = Lesson(
            offering_id=offering_id, extra=entry_id is None, **data.model_dump(exclude={"extra", "comment"})
        )
        await self._repository.create_lesson(lesson)
        created = _lesson_response(lesson, closed=False)
        after = snapshot_lesson(lesson, group_id=group_id)
        if comment:
            after["comment"] = comment
        self._repository.add_audit(
            AuditRecord(
                entity="lesson",
                entity_id=lesson.id,
                action="create",
                actor_id=actor_id,
                before=None,
                after=after,
                created_at=datetime.now(UTC),
            )
        )
        return created

    async def patch_lesson(
        self, user: User, lesson_id: UUID, data: LessonPatch, if_match: str
    ) -> LessonResponse:
        """Изменить занятие после проверки ресурса, срока и версии."""
        is_methodist = bool(set(user.roles) & {"methodist", "admin"})
        if not is_methodist and "teacher" not in user.roles:
            raise ApiError(403, "insufficient_scope", "Нет прав на редактирование занятия")
        locked = await self._repository.get_lesson_for_update(lesson_id)
        if locked is None:
            raise ApiError(404, "not_found", "Занятие журнала не найдено")
        if not is_methodist and not await self._repository.is_assigned(locked.offering, _user_id(user)):
            raise ApiError(403, "insufficient_scope", "Нет доступа к дисциплине журнала")
        if self._access is not None:
            await self._access.require_resource(
                user,
                JournalResource(locked.offering.id, locked.offering.teacher_id, locked.offering.group_id),
                "write",
            )
        require_writable_statement(getattr(locked, "statement_status", None))
        if locked.closed:
            raise ApiError(403, "statement_closed", "Ведомость закрыта")

        now = datetime.now(UTC)
        late = not within_edit_window(locked.lesson.date, now.date())
        if late and not is_methodist:
            raise ApiError(403, "insufficient_scope", "Срок редактирования занятия истёк")
        current = _lesson_response(locked.lesson, closed=False)
        if if_match != current.etag:
            raise LessonPreconditionFailed(current.etag)

        changes = {
            field: value
            for field, value in (
                ("topic", data.topic),
                ("lesson_type", data.lesson_type),
                ("homework", data.homework),
            )
            if value is not None and value != getattr(current, field)
        }
        if not changes:
            return current

        comment = (data.comment or "").strip()
        if late and not comment:
            raise ApiError(422, "business_rule_violation", "Для поздней правки занятия нужен комментарий")
        before = snapshot_lesson(locked.lesson, group_id=locked.offering.group_id)
        self._repository.update_lesson(locked.lesson, changes)
        after = snapshot_lesson(locked.lesson, group_id=locked.offering.group_id)
        if comment:
            after["comment"] = comment
        self._repository.add_audit(
            AuditRecord(
                entity="lesson",
                entity_id=lesson_id,
                action="update",
                actor_id=_audit_actor_id(user),
                before=before,
                after=after,
                created_at=now,
            )
        )
        return _lesson_response(locked.lesson, closed=False)

    async def list_grades(
        self,
        offering_id: UUID,
        *,
        user: User,
        student_id: UUID | None = None,
        lesson_id: UUID | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
    ) -> list[GradeResponse]:
        """Прочитать оценки и добавить данные студентов."""
        if self._access is not None:
            await self._access.require(user, offering_id, "read")
        grades = await self._repository.list_grades(
            offering_id,
            user=user,
            student_id=student_id,
            lesson_id=lesson_id,
            date_from=date_from,
            date_to=date_to,
        )
        names = await self._repository.student_names({grade.student_id for grade in grades})
        return [_grade_response(grade, names[grade.student_id]) for grade in grades]

    async def patch_grade(
        self, grade_id: UUID, actor: User, request: GradePatchRequest, if_match: str
    ) -> GradeResponse:
        """Изменить оценку и подготовить ответ в одной транзакции."""
        async with self._repository.transaction():
            if self._access is not None:
                await self._access.require(
                    actor, grade_id, "write", kind="grade", missing_code="grade_not_found"
                )
            grade = await self._repository.patch_grade(
                grade_id,
                grade_actor_id(actor),
                request.value,
                request.comment,
                if_match,
                actor.roles,
                comment_provided="comment" in request.model_fields_set,
            )
            names = await self._repository.student_names({grade.student_id})
            return _grade_response(grade, names[grade.student_id])

    async def delete_grade(self, grade_id: UUID, actor: User, reason: str) -> None:
        """Удалить оценку и записать аудит в единой транзакции."""
        reason = reason.strip()
        if not 10 <= len(reason) <= 300 or "\x00" in reason:
            raise ApiError(
                422,
                "business_rule_violation",
                "Причина должна содержать от 10 до 300 символов и не включать нулевые символы",
            )
        async with self._repository.transaction():
            if self._access is not None:
                await self._access.require(
                    actor, grade_id, "write", kind="grade", missing_code="grade_not_found"
                )
            await self._repository.delete_grade(grade_id, grade_actor_id(actor), actor.roles, reason)

    async def bulk_create_grades(
        self,
        offering_id: UUID,
        actor_id: UUID,
        key: UUID | None,
        request: GradeBulkRequest,
        *,
        actor_roles: tuple[str, ...] = (),
    ) -> BulkResult:
        """Проверить отдельные записи и передать сохранение в репозиторий."""
        if self._access is not None:
            await self._access.require(
                User(str(actor_id), "", actor_roles), offering_id, "write", missing_code="offering_not_found"
            )
        payload = json.dumps(
            request.model_dump(mode="json", warnings=False),
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=True,
        )
        fingerprint = sha256(payload.encode("utf-8", errors="backslashreplace")).hexdigest()
        items: list[tuple[int, GradeBulkItem]] = []
        errors: list[BulkError] = []
        for index, raw in enumerate(request.items):
            try:
                item = GradeBulkItem.model_validate(raw)
                if not item.weight.is_finite() or not (Decimal("0") <= item.weight <= Decimal("99.99")):
                    raise ValueError("Вес вне диапазона")
                exponent = item.weight.as_tuple().exponent
                if isinstance(exponent, int) and exponent < -2:
                    raise ValueError("Слишком много знаков после запятой")
            except (ValidationError, ValueError):
                errors.append(
                    BulkError(index=index, code="invalid_grade", message="Некорректные данные оценки")
                )
                continue
            items.append((index, item))
        return await self._repository.bulk_create_grades(
            offering_id, actor_id, key, fingerprint, items, errors, actor_roles=actor_roles
        )
