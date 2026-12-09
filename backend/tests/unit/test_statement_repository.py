"""Проверки ограничения доступа к ведомостям при чтении."""

from uuid import uuid4

from sqlalchemy import create_engine, text

from app.models.journal import Statement
from app.repositories.statement_repository import StatementReadScope, statement_query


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
