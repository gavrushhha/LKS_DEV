"""Проверки применения миграций расписания к временной базе."""

import importlib.util
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

from app.models.base import Base
from app.models.schedule_dictionary import ScheduleDiscipline, ScheduleGroup, ScheduleRoom, ScheduleTeacher
from app.models.schedule_snapshot import (
    ActiveScheduleSnapshot,
    ScheduleSnapshot,
    SnapshotEntryAcademicGroup,
    SnapshotEntryDiscipline,
    SnapshotEntryRoom,
    SnapshotEntryStudyGroup,
    SnapshotEntryTeacher,
    SnapshotScheduleEntry,
)

VERSIONS = Path(__file__).resolve().parents[2] / "migrations" / "versions"
MODELS = (
    ScheduleSnapshot,
    SnapshotScheduleEntry,
    ActiveScheduleSnapshot,
    ScheduleGroup,
    ScheduleRoom,
    ScheduleTeacher,
    ScheduleDiscipline,
    SnapshotEntryTeacher,
    SnapshotEntryRoom,
    SnapshotEntryStudyGroup,
    SnapshotEntryDiscipline,
    SnapshotEntryAcademicGroup,
)


def load_revision(filename):
    """Загрузить модуль миграции для применения к отдельной временной базе."""
    spec = importlib.util.spec_from_file_location(filename.removesuffix(".py"), VERSIONS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migrations_create_expected_columns_and_are_reversible():
    first = load_revision("20261127_01_schedule_snapshot.py")
    assert first.down_revision is None
    assert Base.metadata.schema == "education"
    assert all(table.schema == "education" for table in Base.metadata.tables.values())
    engine = create_engine(
        "sqlite:///:memory:", execution_options={"schema_translate_map": {"education": None}}
    )
    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            first.upgrade()
        inspector = inspect(connection)
        assert set(inspector.get_table_names()) == {model.__tablename__ for model in MODELS}
        for model in MODELS:
            assert model.__table__.schema == "education"
            columns = {column["name"] for column in inspector.get_columns(model.__tablename__)}
            assert columns == set(model.__table__.columns.keys())
            pk = set(inspector.get_pk_constraint(model.__tablename__)["constrained_columns"])
            assert pk == {column.name for column in model.__table__.primary_key.columns}
        indexes = dict(
            connection.execute(text("SELECT name, sql FROM sqlite_master WHERE type = 'index'")).all()
        )
        for table in ("schedule_group", "schedule_room", "schedule_teacher", "schedule_discipline"):
            index_name = f"ix_{table}_numeric_id"
            assert index_name in indexes
            assert "CAST(source_id AS BIGINT)" in indexes[index_name]
        with Operations.context(context):
            first.downgrade()
        assert inspect(connection).get_table_names() == []
    engine.dispose()
