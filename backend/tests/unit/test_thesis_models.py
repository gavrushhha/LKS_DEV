"""Проверка целостности работ, версий и рецензий."""

from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, insert
from sqlalchemy.exc import IntegrityError

from app.models.thesis import ThesisReview, ThesisVersion, ThesisWork


@pytest.fixture
def connection():
    """Создать изолированную БД с включённой проверкой внешних ключей."""
    engine = create_engine("sqlite://", execution_options={"schema_translate_map": {"app": None}})
    event.listen(
        engine, "connect", lambda dbapi_connection, _: dbapi_connection.execute("PRAGMA foreign_keys=ON")
    )
    tables = [ThesisWork.__table__, ThesisVersion.__table__, ThesisReview.__table__]
    for table in tables:
        table.create(engine)
    with engine.connect() as conn:
        yield conn
    engine.dispose()


def test_version_unique_per_work_and_review_link(connection):
    """Запретить повторный номер в одной работе и ссылку на отсутствующую версию."""
    work, other, version = uuid4(), uuid4(), uuid4()
    connection.execute(
        insert(ThesisWork),
        [
            {"id": work, "type": "course", "student_id": uuid4(), "supervisor_id": uuid4()},
            {"id": other, "type": "vkr", "student_id": uuid4(), "supervisor_id": uuid4()},
        ],
    )
    connection.execute(
        insert(ThesisVersion),
        [
            {"id": version, "work_id": work, "n": 1, "file_id": uuid4()},
            {"id": uuid4(), "work_id": other, "n": 1, "file_id": uuid4()},
        ],
    )
    with pytest.raises(IntegrityError), connection.begin_nested():
        connection.execute(
            insert(ThesisVersion), {"id": uuid4(), "work_id": work, "n": 1, "file_id": uuid4()}
        )
    with pytest.raises(IntegrityError), connection.begin_nested():
        connection.execute(
            insert(ThesisReview),
            {"id": uuid4(), "version_id": uuid4(), "author_id": uuid4(), "body": "", "decision": "approve"},
        )
    connection.execute(
        insert(ThesisReview),
        {"id": uuid4(), "version_id": version, "author_id": uuid4(), "body": "", "decision": "rework"},
    )


def test_invalid_status_is_rejected(connection):
    """Отклонить состояние, не предусмотренное постановкой."""
    with pytest.raises(IntegrityError), connection.begin_nested():
        connection.execute(
            insert(ThesisWork),
            {
                "id": uuid4(),
                "type": "course",
                "student_id": uuid4(),
                "supervisor_id": uuid4(),
                "status": "unknown",
            },
        )
