"""Проверки ограничения доступа к ведомостям при чтении."""

from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text

from app.models.journal import Statement, StatementStatus
from app.repositories.statement_repository import StatementReadScope, StatementRepository, statement_query


def test_read_scope_restricts_rows() -> None:
    """Проверить роли и объединение доступа преподавателя и куратора."""
    teacher, other = uuid4(), uuid4()
    offering_one, offering_two, offering_three = uuid4(), uuid4(), uuid4()
    statements = [uuid4(), uuid4(), uuid4()]
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(text("ATTACH DATABASE ':memory:' AS education"))
        connection.execute(text("CREATE TABLE education.offering (id TEXT, teacher_id TEXT, group_id TEXT)"))
        connection.execute(text("CREATE TABLE education.statement (id TEXT, offering_id TEXT)"))
        connection.execute(
            text("INSERT INTO education.offering VALUES (:id, :teacher, :group_id)"),
            [
                {"id": offering_one.hex, "teacher": teacher.hex, "group_id": "g1"},
                {"id": offering_two.hex, "teacher": other.hex, "group_id": "g2"},
                {"id": offering_three.hex, "teacher": other.hex, "group_id": "g3"},
            ],
        )
        connection.execute(
            text("INSERT INTO education.statement VALUES (:id, :offering)"),
            [
                {"id": s.hex, "offering": o.hex}
                for s, o in zip(statements, (offering_one, offering_two, offering_three), strict=True)
            ],
        )

        def ids(scope: StatementReadScope) -> set:
            query = statement_query(scope).with_only_columns(Statement.id)
            return set(connection.scalars(query))

        assert ids(StatementReadScope()) == set()
        assert ids(StatementReadScope(teacher_id=teacher)) == {statements[0]}
        assert ids(StatementReadScope(group_ids=("g2",))) == {statements[1]}
        assert ids(StatementReadScope(teacher_id=teacher, group_ids=("g2",))) == set(statements[:2])
        assert ids(StatementReadScope(all_offerings=True)) == set(statements)
    engine.dispose()


def test_list_applies_filters_and_pagination() -> None:
    """Проверить фильтры и границы страницы в запросе к базе."""
    offering_id, period_id = uuid4(), uuid4()
    session = MagicMock()
    session.scalars = AsyncMock()
    session.scalars.return_value = MagicMock()
    session.scalars.return_value.all.return_value = []
    repository = StatementRepository(session)
    coroutine = repository.list(
        StatementReadScope(all_offerings=True),
        offering_id=offering_id,
        period_id=period_id,
        status=StatementStatus.DRAFT,
        limit=5,
        offset=10,
    )
    with pytest.raises(StopIteration) as result:
        coroutine.send(None)
    assert result.value.value == []
    query = session.scalars.await_args.args[0]
    params = query.compile().params
    assert offering_id in params.values()
    assert period_id in params.values()
    assert "draft" in params.values()
    assert params["param_1"] == 5
    assert params["param_2"] == 10


@pytest.mark.parametrize("limit,offset", [(0, 0), (101, 0), (50, -1)])
def test_invalid_page_is_rejected_without_database_access(limit: int, offset: int) -> None:
    """Отклонить неправильную страницу до запроса к базе."""
    session = MagicMock()
    session.scalars = AsyncMock()
    with pytest.raises(ValueError):
        StatementRepository(session).list(StatementReadScope(), limit=limit, offset=offset).send(None)
    session.scalars.assert_not_awaited()
