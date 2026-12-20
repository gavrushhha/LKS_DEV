"""Проверки доступа и жизненный цикл студенческих заявок."""

from datetime import UTC, datetime
from io import BytesIO
from typing import Any
from uuid import UUID, uuid4

from pypdf import PdfReader

from app.core.deps import User
from app.core.errors import ApiError
from app.domain.student_requests import RequestStatus, can_transition
from app.events.outbox import publish
from app.events.types import REQUEST_STATUS_CHANGED, REQUEST_SUBMITTED
from app.integrations.access import AccessClient
from app.models.student_requests import RequestTemplate, StudentRequest
from app.repositories.student_requests import StudentRequestRepository

STAFF = {"methodist", "deanery", "admin"}


def validate_pdf(content: bytes) -> None:
    """Проверить структуру PDF без сохранения содержимого в журнале."""
    if not content.startswith(b"%PDF-"):
        raise ApiError(422, "invalid_file", "Некорректный PDF")
    try:
        PdfReader(BytesIO(content), strict=True)
    except Exception as exc:
        raise ApiError(422, "invalid_file", "Некорректный PDF") from exc


def student_id(user: User) -> UUID:
    """Получить подтверждённый идентификатор студента."""
    if "student" not in user.roles:
        raise ApiError(403, "insufficient_scope", "Недостаточно прав")
    try:
        return UUID(user.id)
    except ValueError as exc:
        raise ApiError(503, "authentication_unavailable", "Личность не подтверждена") from exc


def validate_answers(template: dict[str, Any], answers: dict[str, Any]) -> None:
    """Проверить ответы по снимку поддерживаемых полей шаблона."""
    fields = template.get("fields")
    if template.get("kind") == "study_certificate":
        if answers.get("delivery") not in ("electronic", "paper"):
            raise ApiError(422, "invalid_answers", "Укажите форму выдачи справки")
        location = answers.get("pickup_location")
        if answers["delivery"] == "paper" and (not isinstance(location, str) or not location.strip()):
            raise ApiError(422, "invalid_answers", "Укажите место выдачи справки")
    if not isinstance(fields, list):
        raise ApiError(503, "template_invalid", "Шаблон настроен некорректно")
    definitions: dict[str, dict[str, Any]] = {}
    for field in fields:
        if not isinstance(field, dict) or not isinstance(field.get("name"), str):
            raise ApiError(503, "template_invalid", "Шаблон настроен некорректно")
        name = field["name"]
        if name in definitions or field.get("type") not in ("string", "boolean", "integer"):
            raise ApiError(503, "template_invalid", "Шаблон настроен некорректно")
        if not isinstance(field.get("required", False), bool):
            raise ApiError(503, "template_invalid", "Шаблон настроен некорректно")
        definitions[name] = field
    if answers.keys() - definitions.keys():
        raise ApiError(422, "invalid_answers", "Ответ содержит неизвестное поле")
    for name, field in definitions.items():
        value = answers.get(name)
        if value is None or value == "":
            if field.get("required", False):
                raise ApiError(422, "invalid_answers", "Не заполнено обязательное поле")
            continue
        expected = {"string": str, "boolean": bool, "integer": int}[field["type"]]
        if type(value) is not expected or (isinstance(value, str) and len(value) > 4000):
            raise ApiError(422, "invalid_answers", "Неверное значение поля")


class StudentRequestService:
    """Координация проверок, хранения и транзакционных событий."""

    def __init__(self, repository: StudentRequestRepository, access: AccessClient) -> None:
        self.repo, self.access = repository, access

    async def authorize(
        self, user: User, resource: str, resource_id: str, action: str, *, fresh: bool = False
    ) -> None:
        """Запросить доверенное ресурсное решение."""
        if not await self.access.has_access(user.id, resource, resource_id, action, fresh=fresh):
            raise ApiError(403, "insufficient_scope", "Недостаточно прав")

    async def templates(self, user: User) -> list[RequestTemplate]:
        student_id(user)
        result = []
        for item in await self.repo.templates():
            if await self.access.has_access(user.id, "request_template", str(item.id), "read"):
                result.append(item)
        return result

    async def create(self, user: User, template_id: UUID, answers: dict[str, Any]) -> StudentRequest:
        owner = student_id(user)
        await self.authorize(user, "request_template", str(template_id), "read")
        template = await self.repo.template(template_id)
        if template is None:
            raise ApiError(404, "template_not_found", "Шаблон не найден")
        # Область не принимается от клиента: нужна единственная подтверждённая группа.
        groups = set(user.schedule_group_ids)
        if len(groups) != 1:
            raise ApiError(503, "request_scope_unavailable", "Область студента не определена")
        item = StudentRequest(
            id=uuid4(),
            template_id=template.id,
            student_id=owner,
            scope_id=next(iter(groups)),
            status=RequestStatus.DRAFT,
            answers=answers,
            template_snapshot={
                "code": template.code,
                "version": template.version,
                "title": template.title,
                "kind": template.kind,
                "fields": template.fields.get("fields"),
            },
        )
        self.repo.session.add(item)
        await self.repo.session.commit()
        await self.repo.session.refresh(item)
        return item

    async def get(
        self, user: User, request_id: UUID, *, lock: bool = False, fresh_access: bool = False
    ) -> StudentRequest:
        """Получить заявку после проверки владельца или области сотрудника."""
        item = await self.repo.request(request_id, lock=lock)
        if item is None:
            raise ApiError(404, "request_not_found", "Заявка не найдена")
        owner = "student" in user.roles and student_id(user) == item.student_id
        if not owner and not (set(user.roles) & STAFF and item.status != RequestStatus.DRAFT):
            raise ApiError(403, "insufficient_scope", "Недостаточно прав")
        await self.authorize(
            user, "student_request", str(item.id) if owner else item.scope_id, "read", fresh=fresh_access
        )
        return item

    async def change(self, user: User, item: StudentRequest, target: RequestStatus) -> StudentRequest:
        current = RequestStatus(item.status)
        if target == RequestStatus.ACCEPTED:
            if student_id(user) != item.student_id:
                raise ApiError(403, "insufficient_scope", "Недостаточно прав")
            await self.authorize(user, "student_request", str(item.id), "submit")
            validate_answers(item.template_snapshot, item.answers)
        else:
            if not set(user.roles) & STAFF:
                raise ApiError(403, "insufficient_scope", "Недостаточно прав")
            await self.authorize(user, "student_request", item.scope_id, "write")
        if not can_transition(current, target):
            raise ApiError(409, "invalid_request_transition", "Недопустимый переход состояния")
        paper_certificate = (
            item.template_snapshot.get("kind") == "study_certificate"
            and item.answers.get("delivery") == "paper"
        )
        if (
            target in (RequestStatus.READY, RequestStatus.ISSUED)
            and not paper_certificate
            and not await self.repo.attachments(item.id)
        ):
            raise ApiError(409, "request_result_required", "Сначала прикрепите готовый документ")
        item.status, item.updated_at = target, datetime.now(UTC)
        event = REQUEST_SUBMITTED if target == RequestStatus.ACCEPTED else REQUEST_STATUS_CHANGED
        await publish(self.repo.session, event, str(item.id), {"status": target.value})
        await self.repo.session.commit()
        await self.repo.session.refresh(item)
        return item
