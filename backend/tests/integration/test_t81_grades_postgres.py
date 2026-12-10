"""Проверка API оценок на отдельной PostgreSQL с откатом тестовых данных."""

import os
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.deps import User, get_current_user
from app.core.lks_db import get_lks_session
from app.main import app
from app.models.journal import Grade, JournalStudent, Lesson, Offering
from app.models.schedule_dictionary import ScheduleGroup

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("trusted_resource_access")]


async def test_grades_filtering_on_postgres() -> None:
    """Проверить фильтры, удаление и ответ API на изолированных данных."""
    dsn = os.environ.get("LKS_T81_TEST_DSN", "")
    if not dsn:
        pytest.skip("Укажите LKS_T81_TEST_DSN отдельной тестовой PostgreSQL")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        pytest.fail("Разрешена только отдельная PostgreSQL БД с именем *_test")

    engine = create_async_engine(dsn)
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                async with AsyncSession(bind=connection, expire_on_commit=False) as session:
                    offering_id, student_a, student_b, lesson_a, lesson_b, actor = (uuid4() for _ in range(6))
                    group_id = str(uuid4().int % 9_000_000_000_000_000_000 + 1)
                    now = datetime.now(UTC)
                    session.add(ScheduleGroup(source_id=group_id, title="Тестовая группа"))
                    await session.flush()
                    session.add(
                        Offering(
                            id=offering_id,
                            curriculum_unit_id=uuid4(),
                            teacher_id=actor,
                            group_id=group_id,
                            period_id=uuid4(),
                        )
                    )
                    await session.flush()
                    session.add_all(
                        [
                            Lesson(
                                id=lesson_a,
                                offering_id=offering_id,
                                date=date(2026, 2, 1),
                                pair_number=1,
                                lesson_type="practice",
                            ),
                            Lesson(
                                id=lesson_b,
                                offering_id=offering_id,
                                date=date(2026, 2, 10),
                                pair_number=1,
                                lesson_type="practice",
                            ),
                        ]
                    )
                    await session.flush()

                    def grade(student, lesson, value, *, deleted=False):
                        return Grade(
                            id=uuid4(),
                            offering_id=offering_id,
                            student_id=student,
                            lesson_id=lesson,
                            value=value,
                            grade_type="current",
                            weight=Decimal("1.00"),
                            created_by=actor,
                            created_at=now,
                            updated_at=now,
                            deleted_at=now if deleted else None,
                        )

                    a = grade(student_a, lesson_a, "5")
                    b = grade(student_b, lesson_b, "4")
                    removed = grade(student_b, lesson_a, "3", deleted=True)
                    no_lesson = grade(student_a, None, "4")
                    session.add_all(
                        [
                            a,
                            b,
                            removed,
                            no_lesson,
                            JournalStudent(id=student_a, name="Студент А", group_id=group_id),
                            JournalStudent(id=student_b, name="Студент Б", group_id=group_id),
                        ]
                    )
                    await session.flush()

                    async def session_override() -> AsyncIterator[AsyncSession]:
                        yield session

                    app.dependency_overrides[get_lks_session] = session_override
                    app.dependency_overrides[get_current_user] = lambda: User(
                        str(actor), "test", ("teacher",)
                    )
                    try:
                        async with AsyncClient(
                            transport=ASGITransport(app=app), base_url="http://test"
                        ) as client:
                            path = f"/api/v1/journal/offerings/{offering_id}/grades"

                            async def ids(params=None):
                                response = await client.get(path, params=params)
                                assert response.status_code == 200
                                return {item["id"] for item in response.json()}

                            assert await ids() == {str(a.id), str(b.id), str(no_lesson.id)}
                            assert await ids({"student_id": str(student_a)}) == {str(a.id), str(no_lesson.id)}
                            assert await ids({"lesson_id": str(lesson_a)}) == {str(a.id)}
                            assert await ids({"date_from": "2026-02-02", "date_to": "2026-02-10"}) == {
                                str(b.id)
                            }
                            response = await client.get(path, params={"student_id": str(student_b)})
                            assert response.json()[0]["grade_type"] == "current"
                            assert response.json()[0]["weight"] == 1.0
                    finally:
                        app.dependency_overrides.pop(get_lks_session, None)
                        app.dependency_overrides.pop(get_current_user, None)
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()
