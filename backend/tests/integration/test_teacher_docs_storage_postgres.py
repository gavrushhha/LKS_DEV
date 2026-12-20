"""Проверки модели документооборота и обратимости миграции на PostgreSQL."""

import asyncio
import os
import subprocess
import sys
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import delete, inspect, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.curriculum import IndividualPlan
from app.models.sick_leave import SickLeave
from app.models.teacher_docs import DocApprovalTask, DocItem, DocRouteStep, DocSedRegistration

pytestmark = pytest.mark.integration
BACKEND = Path(__file__).resolve().parents[2]
DOCS_BASE_REVISION = "20261219_03"


@pytest.fixture(scope="module")
def docs_dsn():
    """Подготовить явно выделенную базу и проверить обратимость миграции."""
    dsn = os.getenv("LKS_TEACHER_DOCS_TEST_DSN", "")
    if not dsn:
        if os.getenv("LKS_RUN_INTEGRATION") == "1":
            pytest.fail("Не задана обязательная LKS_TEACHER_DOCS_TEST_DSN")
        pytest.skip("Нужна отдельная PostgreSQL в LKS_TEACHER_DOCS_TEST_DSN")
    url = make_url(dsn)
    assert url.drivername == "postgresql+asyncpg" and (url.database or "").endswith("_test")
    env = os.environ | {"APP_ENV": "dev", "LKS_DB_DSN": dsn}
    for action, target in (("upgrade", "head"), ("downgrade", DOCS_BASE_REVISION), ("upgrade", "head")):
        subprocess.run(  # noqa: S603
            [sys.executable, "-m", "alembic", action, target], cwd=BACKEND, env=env, check=True
        )
    return dsn


@pytest.fixture
async def storage(docs_dsn):
    """Откатить данные каждого сценария внешней транзакцией."""
    engine = create_async_engine(docs_dsn)
    try:
        async with engine.connect() as connection, connection.begin():
            sessions = async_sessionmaker(
                connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
            )
            async with sessions() as session:
                yield session
    finally:
        await engine.dispose()


def _document(**changes):
    return DocItem(**({"owner_teacher_id": uuid4(), "type": "outgoing", "title": "Документ"} | changes))


async def _route(storage):
    doc = _document()
    storage.add(doc)
    await storage.flush()
    step = DocRouteStep(doc_id=doc.id, order=1, assignee_user_id=uuid4())
    storage.add(step)
    await storage.flush()
    return doc, step


async def test_document_route_task_and_archive_round_trip(storage):
    """Сохранить маршрут из трёх шагов, решения согласующих и архивное состояние."""
    doc, step = await _route(storage)
    assert doc.status == "draft"
    storage.add_all(
        [
            DocRouteStep(doc_id=doc.id, order=2, assignee_role="methodist"),
            DocRouteStep(doc_id=doc.id, order=3, assignee_user_id=uuid4()),
        ]
    )
    task = DocApprovalTask(doc_id=doc.id, step_id=step.id, assignee_user_id=step.assignee_user_id)
    storage.add(task)
    await storage.flush()
    assert task.status == "pending"
    for status in ("in_review", "approved", "rejected", "archived"):
        doc.status = status
        await storage.flush()
        await storage.refresh(doc)
        assert doc.status == status
    for status in ("approved", "rejected"):
        task.status = status
        await storage.flush()
        await storage.refresh(task)
        assert task.status == status
    steps = list(
        await storage.scalars(
            select(DocRouteStep).where(DocRouteStep.doc_id == doc.id).order_by(DocRouteStep.order)
        )
    )
    assert [item.order for item in steps] == [1, 2, 3]


@pytest.mark.parametrize(
    "changes",
    [
        {"type": ""},
        {"type": "   "},
        {"title": ""},
        {"title": "   "},
        {"status": "unexpected"},
        {"owner_teacher_id": None},
    ],
)
async def test_invalid_document_cannot_be_inserted(storage, changes):
    """Проверить обязательные поля и допустимые состояния на уровне БД."""
    with pytest.raises(IntegrityError):
        async with storage.begin_nested():
            storage.add(_document(**changes))
            await storage.flush()


@pytest.mark.parametrize(
    "changes",
    [
        {"assignee_user_id": None},
        {"assignee_role": "methodist"},
        {"assignee_user_id": None, "assignee_role": " "},
        {"order": 0},
        {"order": -1},
        {"doc_id": uuid4()},
    ],
)
async def test_invalid_step_is_rejected(storage, changes):
    """Запретить два или ноль адресатов, пустую роль, неверный порядок и чужую ссылку."""
    doc = _document()
    storage.add(doc)
    await storage.flush()
    values = {"doc_id": doc.id, "order": 1, "assignee_user_id": uuid4()} | changes
    with pytest.raises(IntegrityError):
        async with storage.begin_nested():
            storage.add(DocRouteStep(**values))
            await storage.flush()


async def test_step_order_is_unique_within_document(storage):
    """Разрешить одинаковый номер в разных документах и запретить дубль внутри одного."""
    doc, step = await _route(storage)
    with pytest.raises(IntegrityError):
        async with storage.begin_nested():
            storage.add(DocRouteStep(doc_id=doc.id, order=1, assignee_role="methodist"))
            await storage.flush()
    other, other_step = await _route(storage)
    assert other.id != doc.id and other_step.order == step.order


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "unexpected"},
        {"assignee_user_id": None},
        {"step_id": uuid4()},
    ],
)
async def test_invalid_task_is_rejected(storage, changes):
    """Запретить неизвестное состояние, отсутствие согласующего и несуществующий шаг."""
    doc, step = await _route(storage)
    values = {"doc_id": doc.id, "step_id": step.id, "assignee_user_id": uuid4()} | changes
    with pytest.raises(IntegrityError):
        async with storage.begin_nested():
            storage.add(DocApprovalTask(**values))
            await storage.flush()


async def test_task_cannot_reference_another_document_or_duplicate_step(storage):
    """Сохранить согласованность документа и шага, исключить повторную задачу."""
    doc, step = await _route(storage)
    other = _document()
    storage.add(other)
    await storage.flush()
    with pytest.raises(IntegrityError):
        async with storage.begin_nested():
            storage.add(DocApprovalTask(doc_id=other.id, step_id=step.id, assignee_user_id=uuid4()))
            await storage.flush()
    storage.add(DocApprovalTask(doc_id=doc.id, step_id=step.id, assignee_user_id=uuid4()))
    await storage.flush()
    with pytest.raises(IntegrityError):
        async with storage.begin_nested():
            storage.add(DocApprovalTask(doc_id=doc.id, step_id=step.id, assignee_user_id=uuid4()))
            await storage.flush()
    for statement in (
        delete(DocItem).where(DocItem.id == doc.id),
        delete(DocRouteStep).where(DocRouteStep.id == step.id),
    ):
        with pytest.raises(IntegrityError):
            async with storage.begin_nested():
                await storage.execute(statement)


async def test_constraints_apply_to_direct_sql_updates(storage):
    """Проверить ограничения при обходе ORM-конструктора и при UPDATE."""
    doc, step = await _route(storage)
    for statement in (
        update(DocItem).where(DocItem.id == doc.id).values(status="unknown"),
        update(DocRouteStep).where(DocRouteStep.id == step.id).values(assignee_role="methodist"),
    ):
        with pytest.raises(IntegrityError):
            async with storage.begin_nested():
                await storage.execute(statement)
    identifier = uuid4()
    await storage.execute(
        text(
            "INSERT INTO app.doc_item(id,type,title,owner_teacher_id) "
            "VALUES (:id,'outgoing','Документ',:owner)"
        ),
        {"id": identifier, "owner": uuid4()},
    )
    assert (await storage.get(DocItem, identifier)).status == "draft"


async def test_migration_matches_models_and_indexes(storage):
    """Сверить таблицы и индексы с моделями, сохранив прежние схемы приложения."""
    connection = await storage.connection()
    for model in (DocItem, DocRouteStep, DocApprovalTask, DocSedRegistration):
        columns = await connection.run_sync(
            lambda conn, model=model: inspect(conn).get_columns(model.__tablename__, schema="app")
        )
        assert {column["name"]: column["nullable"] for column in columns} == {
            column.name: column.nullable for column in model.__table__.columns
        }
        indexes = await connection.run_sync(
            lambda conn, model=model: inspect(conn).get_indexes(model.__tablename__, schema="app")
        )
        for index in model.__table__.indexes:
            assert any(
                row["name"] == index.name and row["column_names"] == [column.name for column in index.columns]
                for row in indexes
            )
    assert await connection.run_sync(lambda conn: inspect(conn).has_table("sick_leave", schema="app"))
    assert await connection.run_sync(lambda conn: inspect(conn).has_table("lesson", schema="education"))


async def test_downgrade_preserves_existing_data(docs_dsn):
    """Откатить документооборот, сохранив справку и учебный план."""
    engine = create_async_engine(docs_dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    identifier = uuid4()
    plan_id = uuid4()
    try:
        async with sessions() as session, session.begin():
            session.add(
                SickLeave(
                    id=identifier, student_id=uuid4(), from_date=date(2026, 12, 1), to_date=date(2026, 12, 1)
                )
            )
            session.add(
                IndividualPlan(
                    id=plan_id,
                    student_id=uuid4(),
                    program_id=uuid4(),
                    year=2026,
                    source_plan_id=str(plan_id),
                    source_revision="test-revision",
                    max_hours=40,
                    max_credits=Decimal("2"),
                    elective_rules={},
                    updated_at=datetime.now(UTC),
                )
            )
        await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-m", "alembic", "downgrade", DOCS_BASE_REVISION],
            cwd=BACKEND,
            env=os.environ | {"APP_ENV": "dev", "LKS_DB_DSN": docs_dsn},
            check=True,
        )
        async with engine.connect() as connection:
            assert not await connection.run_sync(
                lambda conn: inspect(conn).has_table("doc_item", schema="app")
            )
        async with sessions() as session:
            assert await session.get(SickLeave, identifier) is not None
            plan = await session.get(IndividualPlan, plan_id)
            assert plan is not None and plan.source_revision == "test-revision"
    finally:
        await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=BACKEND,
            env=os.environ | {"APP_ENV": "dev", "LKS_DB_DSN": docs_dsn},
            check=True,
        )
        async with sessions() as session, session.begin():
            await session.execute(delete(SickLeave).where(SickLeave.id == identifier))
            await session.execute(delete(IndividualPlan).where(IndividualPlan.id == plan_id))
        await engine.dispose()
