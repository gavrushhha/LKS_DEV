"""Авторизованная история и переходы попыток пересдачи."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from app.core.deps import User, grade_actor_id
from app.core.errors import ApiError
from app.domain.retakes import RetakeState, require_retake_transition
from app.domain.statement_workflow import statement_state
from app.events.gradebook import mark_gradebook_updated
from app.integrations.access import AccessClient
from app.models.gradebook import RetakeHistory
from app.models.journal import AuditRecord, Statement
from app.repositories.retakes import RetakeRepository
from app.repositories.statement_state import read_statement_status, require_writable_statement
from app.schemas.retakes import RetakeList, RetakeResponse, RetakeTransition
from app.services.gradebook import GradebookService

_TERMINAL_STATES = frozenset({RetakeState.PASSED, RetakeState.FAILED})


def _state(attempt: RetakeHistory) -> RetakeState | None:
    value = attempt.source_state or attempt.local_state
    return RetakeState(value) if value is not None else None


def _source_closure_current(attempt: RetakeHistory, statement: Statement | None) -> bool:
    closed_at = attempt.source_statement_closed_at
    if closed_at is None or attempt.source_statement_status != "closed":
        return False
    return statement is None or (
        statement.status == "closed"
        and statement.source_status == "closed"
        and statement.closed_at is not None
        and statement.closed_at <= closed_at
    )


def _confirmed_result(attempt: RetakeHistory, statement: Statement | None) -> RetakeState | None:
    if (
        not _source_closure_current(attempt, statement)
        or not (attempt.source_result_id and attempt.source_result_id.strip())
        or not (attempt.result_value and attempt.result_value.strip())
        or attempt.result_positive is None
    ):
        return None
    return RetakeState.PASSED if attempt.result_positive else RetakeState.FAILED


def _response(attempt: RetakeHistory, statement: Statement | None) -> RetakeResponse:
    state = _state(attempt)
    if state in _TERMINAL_STATES or attempt.local_state in _TERMINAL_STATES:
        result = _confirmed_result(attempt, statement)
        correcting = result is None or (attempt.source_state is not None and result != state)
        state = result
    else:
        correcting = attempt.source_statement_closed_at is not None and not _source_closure_current(
            attempt, statement
        )
    return RetakeResponse(
        id=attempt.id,
        assessment_id=attempt.gradebook_entry_id,
        attempt_number=attempt.attempt_number,
        scheduled_date=attempt.scheduled_date,
        state=None if correcting else state,
        result=None if correcting else attempt.result_value,
        status_label="На исправлении" if correcting else None,
    )


class RetakeService:
    """История в области зачётки и изменения по отдельным полномочиям УО."""

    def __init__(
        self,
        repository: RetakeRepository,
        reader: GradebookService,
        access: AccessClient,
    ) -> None:
        """Принять общие БД, scoped-чтение и серверные права."""
        self._repository = repository
        self._session = repository.session
        self._reader, self._access = reader, access

    async def history(self, user: User, student_id: UUID, assessment_id: UUID) -> RetakeList:
        """Прочитать попытки только доступной аттестации студента."""
        visible = await self._reader.assessment_ids(user, student_id)
        if assessment_id not in visible:
            raise ApiError(404, "not_found", "Аттестация не найдена")
        rows = await self._repository.history(assessment_id)
        return RetakeList(
            student_id=student_id,
            assessment_id=assessment_id,
            attempts=[_response(attempt, statement) for attempt, statement in rows],
        )

    async def transition(
        self, user: User, student_id: UUID, attempt_id: UUID, change: RetakeTransition
    ) -> RetakeResponse:
        """Проверить УО и атомарно сохранить локальную стадию с аудитом."""
        if not set(user.roles) & {"methodist", "admin"}:
            raise ApiError(403, "insufficient_scope", "Нет полномочия учебного офиса")
        async with self._session.begin():
            entry = await self._repository.entry(student_id, attempt_id)
            if entry is None or entry.offering_id is None:
                raise ApiError(403, "insufficient_scope", "Область попытки не подтверждена")
            offering = await self._repository.lock_offering(entry.offering_id)
            entry = await self._repository.lock_entry(entry.id)
            if offering is not None and entry.offering_id != offering.id:
                raise ApiError(409, "retake_scope_changed", "Привязка аттестации изменилась")
            group = await self._repository.student_group(student_id)
            if (
                offering is None
                or group != offering.group_id
                or (
                    "admin" not in user.roles
                    and group not in user.gradebook_group_ids
                    and offering.id not in user.gradebook_offering_ids
                )
            ):
                raise ApiError(403, "insufficient_scope", "Нет доступа к области пересдачи")
            for resource, identifier in (("offering", str(offering.id)), ("group", offering.group_id)):
                if not await self._access.has_access(user.id, resource, identifier, "retake_transition"):
                    raise ApiError(
                        403, "insufficient_scope", "Нет отдельного полномочия управления попытками"
                    )
            attempt = await self._repository.lock_attempt(attempt_id)
            current = _state(attempt)
            if current != change.expected_state:
                raise ApiError(409, "retake_state_conflict", "Состояние попытки изменилось")
            require_retake_transition(current, change.state)
            if attempt.source_state is not None:
                raise ApiError(409, "retake_source_controlled", "Состояние попытки управляется источником")
            statement = await self._repository.source_statement(attempt)
            if change.state in _TERMINAL_STATES:
                if _confirmed_result(attempt, statement) != change.state:
                    raise ApiError(
                        409, "retake_result_unconfirmed", "Итог попытки не подтверждён закрытой ведомостью"
                    )
            else:
                if statement is not None:
                    require_writable_statement(
                        statement_state(
                            statement.source_status or statement.status,
                            workflow_state=statement.workflow_state,
                            fixed_at=statement.fixed_at,
                            signed_at=statement.signed_at,
                            signature_stub=statement.signature_stub,
                            closed_at=statement.closed_at,
                        ),
                        closed_status=409,
                    )
                require_writable_statement(
                    await read_statement_status(self._session, offering.id), closed_status=409
                )
                if attempt.source_statement_closed_at is not None or attempt.source_statement_status not in {
                    "noMark",
                    "partFill",
                    "fullFill",
                    "draft",
                }:
                    raise ApiError(
                        409, "retake_statement_locked", "Исходная ведомость пересдачи заблокирована"
                    )
            before = {"state": current}
            attempt.local_state = change.state
            self._session.add(
                AuditRecord(
                    id=uuid4(),
                    entity="retake",
                    entity_id=attempt.id,
                    action="updated",
                    actor_id=grade_actor_id(user),
                    before=before,
                    after={"state": change.state, "reason": change.reason},
                    created_at=datetime.now(UTC),
                )
            )
            await mark_gradebook_updated(self._session, (student_id,), "retake_state")
            await self._session.flush()
            return _response(attempt, statement)
