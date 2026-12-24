"""Проверки изменения оценки, ETag и аудита."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from httpx import AsyncClient

from app.api.v1.journal import require_grade_patch_access
from app.core.deps import User, get_current_user
from app.core.errors import ApiError
from app.core.journal_deps import get_journal_service
from app.core.lks_db import get_lks_session
from app.domain.rules import grade_etag
from app.main import app
from app.models.grading_scale import GradingScale
from app.models.journal import Grade, Lesson, Offering
from app.repositories.journal_repository import JournalRepository
from app.schemas.journal import GradePatchRequest
from app.services.journal_service import JournalService

pytestmark = pytest.mark.usefixtures("trusted_resource_access", "isolated_gradebook_updates")


def setup_repository(hours: int = 1):
    """Подготовить синтетическую оценку и подмену сессии."""
    grade_id, offering_id, actor_id, student_id, scale_id = (uuid4() for _ in range(5))
    grade = Grade(
        id=grade_id,
        offering_id=offering_id,
        student_id=student_id,
        lesson_id=None,
        value="5",
        grade_type="current",
        weight=Decimal("1"),
        comment=None,
        created_at=datetime.now(UTC) - timedelta(hours=hours),
        updated_at=datetime.now(UTC),
    )
    offering = Offering(
        id=offering_id,
        period_id=uuid4(),
        teacher_id=actor_id,
        curriculum_unit_id=uuid4(),
        group_id="1",
        grading_scale_id=scale_id,
    )
    session = MagicMock()
    session.scalar = AsyncMock(side_effect=[offering_id, offering, grade, None, None])
    session.get = AsyncMock(return_value=GradingScale(id=scale_id, name="Тест", values=["4", "5"]))
    session.flush = AsyncMock()
    return JournalRepository(session), session, grade, actor_id


async def test_patch_rejects_stale_etag() -> None:
    """При устаревшей версии вернуть 412 с текущим ETag без записи."""
    repo, session, grade, actor = setup_repository()
    with pytest.raises(ApiError) as error:
        await repo.patch_grade(grade.id, actor, "4", "Причина изменения", '"stale"', ("teacher",))
    assert error.value.status_code == 412
    assert error.value.headers["ETag"] == grade_etag(grade.id, grade.updated_at)
    session.add.assert_not_called()


async def test_patch_rejects_value_outside_scale() -> None:
    """Отклонить оценку вне шкалы без изменения записи и аудита."""
    repo, session, grade, actor = setup_repository()
    with pytest.raises(ApiError) as error:
        await repo.patch_grade(
            grade.id, actor, "9", "Причина изменения", grade_etag(grade.id, grade.updated_at), ("teacher",)
        )
    assert error.value.status_code == 422
    assert error.value.code == "business_rule_violation"
    assert grade.value == "5"
    session.add.assert_not_called()
    session.flush.assert_not_awaited()


@pytest.mark.parametrize(("hours", "value"), [(1, "4"), (25, "5")])
async def test_patch_requires_comment(hours, value) -> None:
    """Не разрешать понижение или позднюю правку без комментария."""
    repo, session, grade, actor = setup_repository(hours)
    with pytest.raises(ApiError) as error:
        await repo.patch_grade(
            grade.id, actor, value, None, grade_etag(grade.id, grade.updated_at), ("teacher",)
        )
    assert error.value.status_code == 422
    session.add.assert_not_called()


async def test_patch_saves_change_and_audit(isolated_gradebook_updates: AsyncMock) -> None:
    """Записать старое и новое значение при разрешённой правке."""
    repo, session, grade, actor = setup_repository()
    old_tag = grade_etag(grade.id, grade.updated_at)
    updated = await repo.patch_grade(grade.id, actor, "4", "Причина изменения", old_tag, ("teacher",))
    isolated_gradebook_updates.assert_awaited_once_with(session, (grade.student_id,), "journal_grade")
    assert updated.value == "4"
    assert grade_etag(grade.id, grade.updated_at) != old_tag
    audit = session.add.call_args.args[0]
    assert audit.before["value"] == "5"
    assert audit.after["value"] == "4"
    assert audit.actor_id == actor


@pytest.mark.parametrize("environment", ["stage", "prod"])
async def test_patch_closed_by_default(client: AsyncClient, monkeypatch, environment) -> None:
    """Запретить изменение без интеграции прав."""
    monkeypatch.setattr("app.core.deps.settings.app_env", environment)
    response = await client.patch(
        f"/api/v1/journal/grades/{uuid4()}",
        json={"value": "5"},
        headers={"Authorization": "Bearer test", "If-Match": '"test"'},
    )
    assert response.status_code == 503
    assert response.json()["code"] == "authentication_unavailable"


async def test_name_lookup_failure_aborts_transaction() -> None:
    """Передать ошибку справочника в транзакцию для её отката."""
    repo = MagicMock()
    transaction = repo.transaction.return_value
    transaction.__aenter__ = AsyncMock()
    transaction.__aexit__ = AsyncMock(return_value=False)
    repo.patch_grade = AsyncMock(return_value=MagicMock(student_id=uuid4()))
    repo.student_names = AsyncMock(side_effect=ApiError(503, "student_directory_unavailable", "Недоступен"))
    with pytest.raises(ApiError):
        await JournalService(repo).patch_grade(
            uuid4(),
            User(id=str(uuid4()), login="test", roles=("teacher",)),
            GradePatchRequest(value="5"),
            '"tag"',
        )
    assert transaction.__aexit__.await_args.args[0] is ApiError


async def test_patch_returns_etag_header(client: AsyncClient) -> None:
    """Передать новый ETag клиенту при тестовой подмене зависимостей."""
    from app.schemas.common import Ref
    from app.schemas.journal import GradeResponse

    grade_id, actor, offering, student = (uuid4() for _ in range(4))
    now = datetime.now(UTC)
    result = GradeResponse(
        id=grade_id,
        offering_id=offering,
        lesson_id=None,
        student=Ref(id=str(student), name="Тест"),
        value="5",
        grade_type="current",
        weight=1.0,
        comment=None,
        created_at=now,
        updated_at=now,
        etag='"new"',
    )
    service = MagicMock()
    service.patch_grade = AsyncMock(return_value=result)

    async def allow():
        return User(id=str(actor), login="test", roles=("teacher",))

    app.dependency_overrides[require_grade_patch_access] = allow
    app.dependency_overrides[get_journal_service] = lambda: service
    try:
        response = await client.patch(
            f"/api/v1/journal/grades/{grade_id}", json={"value": "5"}, headers={"If-Match": '"old"'}
        )
        assert response.status_code == 200
        assert response.headers["etag"] == '"new"'
    finally:
        app.dependency_overrides.pop(require_grade_patch_access, None)
        app.dependency_overrides.pop(get_journal_service, None)


async def test_stale_patch_error_includes_current_etag(client: AsyncClient) -> None:
    """Вернуть RFC 9457 и текущий ETag при конфликте версий."""
    actor = uuid4()
    service = MagicMock()
    service.patch_grade = AsyncMock(
        side_effect=ApiError(412, "precondition_failed", "Конфликт", headers={"ETag": '"current"'})
    )

    async def allow():
        return User(id=str(actor), login="test", roles=("teacher",))

    app.dependency_overrides[require_grade_patch_access] = allow
    app.dependency_overrides[get_journal_service] = lambda: service
    try:
        response = await client.patch(
            f"/api/v1/journal/grades/{uuid4()}", json={"value": "5"}, headers={"If-Match": '"old"'}
        )
        assert response.status_code == 412
        assert response.headers["etag"] == '"current"'
        assert response.headers["content-type"].startswith("application/problem+json")
    finally:
        app.dependency_overrides.pop(require_grade_patch_access, None)
        app.dependency_overrides.pop(get_journal_service, None)


async def test_patch_closed_statement_rejected() -> None:
    """Не менять оценку после закрытия ведомости."""
    repo, session, grade, actor = setup_repository()
    session.scalar.side_effect = [
        grade.offering_id,
        Offering(
            id=grade.offering_id,
            period_id=uuid4(),
            teacher_id=actor,
            curriculum_unit_id=uuid4(),
            group_id="1",
        ),
        grade,
        True,
        "closed",
    ]
    with pytest.raises(ApiError) as error:
        await repo.patch_grade(
            grade.id, actor, "4", "Причина изменения", grade_etag(grade.id, grade.updated_at), ("teacher",)
        )
    assert error.value.code == "statement_closed"
    session.add.assert_not_called()


@pytest.mark.parametrize("age", [31, 365])
async def test_teacher_can_edit_old_lesson_with_audit(age) -> None:
    """Разрешить преподавателю давнюю правку своей оценки с прежним аудитом."""
    repo, session, grade, actor = setup_repository()
    grade.lesson_id = uuid4()
    scale = GradingScale(id=uuid4(), name="Тест", values=["4", "5"])
    lesson = Lesson(
        id=grade.lesson_id,
        offering_id=grade.offering_id,
        date=(datetime.now(UTC) - timedelta(days=age)).date(),
    )
    session.get = AsyncMock(side_effect=[scale, lesson])
    result = await repo.patch_grade(
        grade.id, actor, "4", "Причина изменения", grade_etag(grade.id, grade.updated_at), ("teacher",)
    )
    assert result.value == "4"
    audit = session.add.call_args.args[0]
    assert audit.actor_id == actor and audit.before["value"] == "5" and audit.after["value"] == "4"


async def test_other_teacher_cannot_patch_grade() -> None:
    """Отклонить правку оценки чужой дисциплины до раскрытия версии."""
    repo, session, grade, _ = setup_repository()
    with pytest.raises(ApiError) as error:
        await repo.patch_grade(
            grade.id, uuid4(), "4", "Причина изменения", grade_etag(grade.id, grade.updated_at), ("teacher",)
        )
    assert error.value.status_code == 403
    session.add.assert_not_called()


@pytest.mark.parametrize(("comment", "allowed"), [(None, False), ("Причина изменения", True)])
async def test_methodist_old_lesson_requires_comment(comment, allowed) -> None:
    """Разрешить методисту старую правку только с комментарием."""
    repo, session, grade, actor = setup_repository(hours=25)
    grade.lesson_id = uuid4()
    scale = GradingScale(id=uuid4(), name="Тест", values=["4", "5"])
    lesson = Lesson(
        id=grade.lesson_id,
        offering_id=grade.offering_id,
        date=(datetime.now(UTC) - timedelta(days=31)).date(),
    )
    session.get = AsyncMock(side_effect=[scale, lesson])
    if allowed:
        result = await repo.patch_grade(
            grade.id, actor, "4", comment, grade_etag(grade.id, grade.updated_at), ("methodist",)
        )
        assert result.value == "4"
        assert session.add.call_args.args[0].actor_id == actor
    else:
        with pytest.raises(ApiError) as error:
            await repo.patch_grade(
                grade.id, actor, "4", comment, grade_etag(grade.id, grade.updated_at), ("methodist",)
            )
        assert error.value.status_code == 422
        session.add.assert_not_called()


async def test_omitted_comment_is_preserved() -> None:
    """Не стирать предыдущий комментарий, когда поле отсутствует в PATCH."""
    repo, session, grade, actor = setup_repository()
    grade.value = "4"
    grade.comment = "Старый комментарий"
    updated = await repo.patch_grade(
        grade.id,
        actor,
        "5",
        None,
        grade_etag(grade.id, grade.updated_at),
        ("teacher",),
        comment_provided=False,
    )
    assert updated.comment == "Старый комментарий"
    assert session.add.call_args.args[0].after["comment"] == "Старый комментарий"


async def test_patch_access_requires_valid_role_and_identifier() -> None:
    """Отклонить читателя и неподтверждённый идентификатор автора."""
    with pytest.raises(ApiError) as forbidden:
        await require_grade_patch_access(uuid4(), User(id=str(uuid4()), login="test", roles=("student",)))
    assert forbidden.value.status_code == 403
    with pytest.raises(ApiError) as unavailable:
        await require_grade_patch_access(uuid4(), User(id="dev", login="test", roles=("methodist",)))
    assert unavailable.value.status_code == 503
    teacher = User(id=str(uuid4()), login="test", roles=("teacher",))
    assert await require_grade_patch_access(uuid4(), teacher) == teacher


@pytest.mark.parametrize(
    ("delta", "comment", "allowed"),
    [
        (timedelta(hours=24), None, True),
        (timedelta(hours=24, microseconds=1), None, False),
        (timedelta(hours=25), "123456789", False),
        (timedelta(hours=25), "1234567890", True),
    ],
)
async def test_comment_boundary_and_length(monkeypatch, delta, comment, allowed) -> None:
    """Проверить границу 24 часов и минимальную длину комментария."""
    fixed = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
    clock = MagicMock(wraps=datetime)
    clock.now.return_value = fixed
    monkeypatch.setattr("app.repositories.journal_repository.datetime", clock)
    repo, session, grade, actor = setup_repository()
    grade.value = "4"
    grade.created_at = fixed - delta
    grade.updated_at = fixed - timedelta(minutes=1)
    etag = grade_etag(grade.id, grade.updated_at)
    if allowed:
        result = await repo.patch_grade(grade.id, actor, "5", comment, etag, ("teacher",))
        assert result.value == "5"
        session.add.assert_called_once()
    else:
        with pytest.raises(ApiError) as error:
            await repo.patch_grade(grade.id, actor, "5", comment, etag, ("teacher",))
        assert error.value.status_code == 422
        session.add.assert_not_called()


async def test_missing_grade_is_not_found() -> None:
    """Вернуть 404 для отсутствующей или мягко удалённой оценки."""
    session = MagicMock()
    session.scalar = AsyncMock(return_value=None)
    with pytest.raises(ApiError) as error:
        await JournalRepository(session).patch_grade(uuid4(), uuid4(), "5", None, '"old"', ("teacher",))
    assert error.value.status_code == 404
    session.add.assert_not_called()


async def test_patch_always_changes_version_when_clock_is_equal(monkeypatch) -> None:
    """Не сохранять прежний ETag при совпадении времени двух правок."""
    fixed = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
    clock = MagicMock(wraps=datetime)
    clock.now.return_value = fixed
    monkeypatch.setattr("app.repositories.journal_repository.datetime", clock)
    repo, _, grade, actor = setup_repository()
    grade.value = "4"
    grade.created_at = fixed - timedelta(hours=1)
    grade.updated_at = fixed
    previous = grade_etag(grade.id, grade.updated_at)
    result = await repo.patch_grade(grade.id, actor, "5", None, previous, ("teacher",))
    assert grade_etag(result.id, result.updated_at) != previous


async def test_patch_route_runs_service_and_repository(client: AsyncClient, monkeypatch) -> None:
    """Проверить связку HTTP, сервиса, репозитория и аудита на синтетических данных."""
    _, session, grade, actor = setup_repository()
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

    monkeypatch.setattr(
        "app.repositories.journal_repository.JournalRepository.student_names",
        AsyncMock(return_value={grade.student_id: "Тестовый студент"}),
    )
    app.dependency_overrides[get_current_user] = current_user
    app.dependency_overrides[get_lks_session] = session_override
    try:
        response = await client.patch(
            f"/api/v1/journal/grades/{grade.id}",
            json={"value": "4", "comment": "Причина изменения"},
            headers={"If-Match": grade_etag(grade.id, grade.updated_at)},
        )
        assert response.status_code == 200
        assert response.json()["value"] == "4"
        assert response.json()["student"]["id"] == str(grade.student_id)
        assert response.headers["etag"] == response.json()["etag"]
        assert session.add.call_args.args[0].before["value"] == "5"
        assert session.begin.return_value.__aexit__.await_args.args[0] is None
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_lks_session, None)
