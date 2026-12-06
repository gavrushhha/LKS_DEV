"""Проверка успешного чтения оценок при тестовой подмене интеграций."""

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from httpx import AsyncClient

from app.api.v1.journal import require_grade_read_access
from app.core.journal_deps import get_journal_service
from app.main import app
from app.services.journal_service import JournalService


async def test_grades_response_with_test_dependencies(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Проверить поля ответа и передачу фильтра студента в репозиторий."""
    offering, student, grade_id = uuid4(), uuid4(), uuid4()
    now = datetime.now(UTC)
    grade = SimpleNamespace(
        id=grade_id,
        offering_id=offering,
        lesson_id=None,
        student_id=student,
        value="5",
        grade_type="current",
        weight=Decimal("1.00"),
        comment=None,
        created_at=now,
        updated_at=now,
    )
    repository = MagicMock()
    repository.list_grades = AsyncMock(return_value=[grade])
    monkeypatch.setattr(
        "app.services.journal_service.resolve_student_names",
        AsyncMock(return_value={student: "Тестовый студент"}),
    )

    async def allow() -> None:
        pass

    app.dependency_overrides[require_grade_read_access] = allow
    app.dependency_overrides[get_journal_service] = lambda: JournalService(repository)
    try:
        response = await client.get(
            f"/api/v1/journal/offerings/{offering}/grades", params={"student_id": str(student)}
        )
        assert response.status_code == 200
        item = response.json()[0]
        assert item["student"] == {"id": str(student), "name": "Тестовый студент"}
        assert item["value"] == "5"
        assert item["grade_type"] == "current"
        assert item["weight"] == 1.0
        assert repository.list_grades.await_args.kwargs["student_id"] == student
    finally:
        app.dependency_overrides.pop(require_grade_read_access, None)
        app.dependency_overrides.pop(get_journal_service, None)
