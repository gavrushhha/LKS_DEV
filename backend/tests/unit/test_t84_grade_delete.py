"""Проверки мягкого удаления оценки и записи в аудит."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from httpx import AsyncClient

from app.api.v1.journal import require_grade_delete_access
from app.core.deps import User, get_current_user
from app.core.errors import ApiError
from app.core.journal_deps import get_journal_service
from app.core.lks_db import get_lks_session
from app.main import app
from app.models.journal import Grade, Lesson, Offering
from app.repositories.journal_repository import JournalRepository
from app.services.journal_service import JournalService

pytestmark = pytest.mark.usefixtures("trusted_resource_access", "isolated_gradebook_updates")


def make_repository(status=None):
    """Подготовить синтетическую оценку и сессию."""
    grade_id, offering_id, actor_id, student_id = (uuid4() for _ in range(4))
    now = datetime.now(UTC)
    grade = Grade(
        id=grade_id,
        offering_id=offering_id,
        student_id=student_id,
        lesson_id=None,
        value="5",
        grade_type="current",
        weight=Decimal("1"),
        comment="Тест",
        created_by=actor_id,
        created_at=now,
        updated_at=now,
        deleted_at=None,
    )
    offering = Offering(
        id=offering_id, period_id=uuid4(), teacher_id=actor_id, curriculum_unit_id=uuid4(), group_id="1"
    )
    session = MagicMock()
    session.scalar = AsyncMock(side_effect=[offering_id, offering, grade, None, status])
    session.flush = AsyncMock()
    return JournalRepository(session), session, grade, actor_id


async def test_delete_marks_record_and_records_reason(isolated_gradebook_updates: AsyncMock) -> None:
    """Сохранить прежнее значение, причину и автора удаления."""
    repo, session, grade, actor = make_repository()
    await repo.delete_grade(grade.id, actor, ("teacher",), "Ошибка ввода")
    isolated_gradebook_updates.assert_awaited_once_with(session, (grade.student_id,), "journal_grade")
    assert grade.deleted_at is not None
    audit = session.add.call_args.args[0]
    assert audit.action == "deleted"
    assert audit.actor_id == actor
    assert audit.before["value"] == "5"
    assert audit.before["deleted_at"] is None
    assert audit.after["reason"] == "Ошибка ввода"
    session.flush.assert_awaited_once()


async def test_delete_missing_or_already_deleted_is_404() -> None:
    """Не записывать повторный аудит для отсутствующей оценки."""
    session = MagicMock()
    session.scalar = AsyncMock(return_value=None)
    with pytest.raises(ApiError) as error:
        await JournalRepository(session).delete_grade(uuid4(), uuid4(), ("teacher",), "Ошибка")
    assert error.value.status_code == 404
    session.add.assert_not_called()


async def test_delete_other_teacher_is_forbidden() -> None:
    """Запретить удаление оценки чужой дисциплины."""
    repo, session, grade, _ = make_repository()
    with pytest.raises(ApiError) as error:
        await repo.delete_grade(grade.id, uuid4(), ("teacher",), "Ошибка")
    assert error.value.status_code == 403
    session.add.assert_not_called()


async def test_delete_closed_statement_is_forbidden() -> None:
    """Не удалять оценки после закрытия ведомости."""
    repo, session, grade, actor = make_repository("closed")
    with pytest.raises(ApiError) as error:
        await repo.delete_grade(grade.id, actor, ("teacher",), "Ошибка")
    assert error.value.code == "statement_closed"
    session.add.assert_not_called()


@pytest.mark.parametrize(
    ("roles", "reason", "allowed"),
    [
        (("teacher",), "Длинная причина", False),
        (("methodist",), "Причина удаления", True),
        (("methodist",), "Длинная причина", True),
    ],
)
async def test_old_lesson_requires_methodist_comment(roles, reason, allowed) -> None:
    """Проверить срок и комментарий при удалении старой оценки."""
    repo, session, grade, actor = make_repository()
    grade.lesson_id = uuid4()
    session.get = AsyncMock(
        return_value=Lesson(
            id=grade.lesson_id,
            offering_id=grade.offering_id,
            date=(datetime.now(UTC) - timedelta(days=31)).date(),
        )
    )
    if allowed:
        await repo.delete_grade(grade.id, actor, roles, reason)
        assert grade.deleted_at is not None
    else:
        with pytest.raises(ApiError):
            await repo.delete_grade(grade.id, actor, roles, reason)
        session.add.assert_not_called()


@pytest.mark.parametrize("reason", ["   ", "Некорректная\x00причина"])
async def test_delete_service_rejects_invalid_reason(reason: str) -> None:
    """Не открывать транзакцию для недопустимой причины."""
    repo = MagicMock()
    actor = User(id=str(uuid4()), login="test", roles=("teacher",))
    with pytest.raises(ApiError) as error:
        await JournalService(repo).delete_grade(uuid4(), actor, reason)
    assert error.value.status_code == 422
    repo.transaction.assert_not_called()


async def test_delete_forbidden_for_student_and_fake_identity() -> None:
    """Не принимать читателя или неподтверждённый идентификатор."""
    with pytest.raises(ApiError) as student:
        await require_grade_delete_access(uuid4(), User(id=str(uuid4()), login="test", roles=("student",)))
    assert student.value.status_code == 403
    with pytest.raises(ApiError) as fake:
        await require_grade_delete_access(uuid4(), User(id="dev", login="external", roles=("methodist",)))
    assert fake.value.status_code == 503


async def test_delete_returns_204_with_synthetic_identity(client: AsyncClient) -> None:
    """Передать причину в сервис и вернуть пустой ответ."""
    user = User(id=str(uuid4()), login="test", roles=("teacher",))
    service = MagicMock()
    service.delete_grade = AsyncMock()

    async def current_user():
        return user

    app.dependency_overrides[get_current_user] = current_user
    app.dependency_overrides[get_journal_service] = lambda: service
    try:
        grade_id = uuid4()
        response = await client.delete(
            f"/api/v1/journal/grades/{grade_id}", params={"reason": "Причина удаления"}
        )
        assert response.status_code == 204
        assert response.content == b""
        service.delete_grade.assert_awaited_once_with(grade_id, user, "Причина удаления")
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_journal_service, None)


async def test_audit_failure_rolls_back_service_transaction() -> None:
    """Передать сбой аудита в менеджер транзакции для отката."""
    repo = MagicMock()
    transaction = repo.transaction.return_value
    transaction.__aenter__ = AsyncMock()
    transaction.__aexit__ = AsyncMock(return_value=False)
    repo.delete_grade = AsyncMock(side_effect=RuntimeError("failure"))
    user = User(id=str(uuid4()), login="test", roles=("teacher",))
    with pytest.raises(RuntimeError):
        await JournalService(repo).delete_grade(uuid4(), user, "Ошибка ввода")
    assert transaction.__aexit__.await_args.args[0] is RuntimeError


async def test_delete_route_runs_service_and_repository(client: AsyncClient) -> None:
    """Проверить связку HTTP, прав, сервиса, репозитория и аудита."""
    _, session, grade, actor = make_repository()
    # JournalAccess проверяет наличие проекции до запросов репозитория.
    session.scalar.side_effect = [None, *session.scalar.side_effect]
    session.execute = AsyncMock(
        return_value=MagicMock(
            one_or_none=lambda: Offering(id=grade.offering_id, teacher_id=actor, group_id="1")
        )
    )
    session.begin.return_value.__aenter__ = AsyncMock()
    session.begin.return_value.__aexit__ = AsyncMock(return_value=False)
    user = User(id=str(actor), login="test", roles=("teacher",))

    async def current_user():
        return user

    async def session_override():
        yield session

    app.dependency_overrides[get_current_user] = current_user
    app.dependency_overrides[get_lks_session] = session_override
    try:
        response = await client.delete(
            f"/api/v1/journal/grades/{grade.id}", params={"reason": "Ошибка ввода"}
        )
        assert response.status_code == 204
        assert grade.deleted_at is not None
        assert session.add.call_args.args[0].after["reason"] == "Ошибка ввода"
        assert session.begin.return_value.__aexit__.await_args.args[0] is None
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_lks_session, None)


@pytest.mark.parametrize("reason", [None, "", "ab", "x" * 301])
async def test_delete_requires_valid_reason_at_http_boundary(client: AsyncClient, reason) -> None:
    """Отклонить отсутствующую, пустую и слишком длинную причину."""
    user = User(id=str(uuid4()), login="test", roles=("teacher",))
    service = MagicMock()
    service.delete_grade = AsyncMock()

    async def current_user():
        return user

    app.dependency_overrides[get_current_user] = current_user
    app.dependency_overrides[get_journal_service] = lambda: service
    try:
        params = {} if reason is None else {"reason": reason}
        response = await client.delete(f"/api/v1/journal/grades/{uuid4()}", params=params)
        assert response.status_code == 400
        assert response.headers["content-type"].startswith("application/problem+json")
        service.delete_grade.assert_not_awaited()
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_journal_service, None)


def test_delete_openapi_matches_reason_contract() -> None:
    """Описать обязательную причину и ответ 204 в OpenAPI."""
    operation = app.openapi()["paths"]["/api/v1/journal/grades/{grade_id}"]["delete"]
    reason = next(p for p in operation["parameters"] if p["name"] == "reason")
    assert reason["in"] == "query" and reason["required"] is True
    assert reason["schema"]["minLength"] == 10 and reason["schema"]["maxLength"] == 300
    assert "204" in operation["responses"]


@pytest.mark.parametrize("environment", ["stage", "prod"])
async def test_external_identity_requires_uuid(environment, monkeypatch):
    monkeypatch.setattr("app.core.deps.settings.app_env", environment)
    with pytest.raises(ApiError) as error:
        await require_grade_delete_access(uuid4(), User("dev", "dev", ("methodist",)))
    assert error.value.code == "authentication_unavailable"
    actor = User(str(uuid4()), "external", ("teacher",))
    assert await require_grade_delete_access(uuid4(), actor) == actor
