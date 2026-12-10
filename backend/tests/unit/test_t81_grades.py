"""Проверки фильтрации оценок и закрытого по умолчанию доступа."""

from datetime import date
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from app.core.deps import User, get_current_user
from app.core.lks_db import get_lks_session
from app.main import app
from app.repositories.journal_repository import JournalRepository
from app.schemas.journal import GradeBulkRequest


async def test_grade_query_filters_active_records_and_lesson_dates() -> None:
    """Проверить фильтры и исключение удалённых оценок в SQL."""
    session = MagicMock()
    session.scalars = AsyncMock()
    session.scalars.return_value = MagicMock()
    session.scalars.return_value.all.return_value = []
    offering, student, lesson = uuid4(), uuid4(), uuid4()
    assert (
        await JournalRepository(session).list_grades(
            offering,
            user=User("", "", ("methodist",)),
            student_id=student,
            lesson_id=lesson,
            date_from=date(2026, 1, 1),
            date_to=date(2026, 1, 31),
        )
        == []
    )
    query = session.scalars.await_args.args[0]
    compiled = query.compile(dialect=postgresql.dialect())
    sql = str(compiled)
    assert "grade.deleted_at IS NULL" in sql
    assert "JOIN education.lesson" in sql
    assert "lesson.date >=" in sql and "lesson.date <=" in sql
    assert {offering, student, lesson}.issubset(set(compiled.params.values()))


async def test_grade_query_without_period_keeps_grades_without_lesson() -> None:
    """Не исключать оценки без занятия, если период не задан."""
    session = MagicMock()
    session.scalars = AsyncMock()
    session.scalars.return_value = MagicMock()
    session.scalars.return_value.all.return_value = []
    await JournalRepository(session).list_grades(uuid4(), user=User("", "", ("methodist",)))
    assert "JOIN" not in str(session.scalars.await_args.args[0])


async def test_grades_denied_for_unknown_role(client: AsyncClient) -> None:
    """Не раскрывать оценки без проверки прав на группу и дисциплину."""

    async def session_override():
        yield MagicMock()

    app.dependency_overrides[get_current_user] = lambda: User("", "", ("unknown",))
    app.dependency_overrides[get_lks_session] = session_override
    try:
        response = await client.get(
            f"/api/v1/journal/offerings/{uuid4()}/grades", headers={"Authorization": "Bearer test"}
        )
        assert response.status_code == 403
        assert response.json()["code"] == "insufficient_scope"
    finally:
        app.dependency_overrides.pop(get_lks_session, None)
        app.dependency_overrides.pop(get_current_user, None)


def test_bulk_request_rejects_more_than_500_records() -> None:
    """Ограничить число оценок согласно контракту."""
    item = {"student_id": str(uuid4()), "value": "5", "grade_type": "current"}
    assert len(GradeBulkRequest.model_validate({"items": [item] * 500}).items) == 500
    with pytest.raises(ValidationError):
        GradeBulkRequest.model_validate({"items": [item] * 501})


pytestmark = pytest.mark.usefixtures("trusted_resource_access")
