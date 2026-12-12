"""Проверка локального шаблона и очереди Тандема в тестовой PostgreSQL."""

import asyncio
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from app.core.deps import User, get_current_user
from app.main import app
from app.repositories.grading_scale_repository import GradingScaleRepository
from app.schemas.dictionaries import GradingScaleCreate

pytestmark = pytest.mark.integration
BACKEND = Path(__file__).resolve().parents[2]


@pytest.fixture
async def grading_scale_engine() -> AsyncIterator[AsyncEngine]:
    """Подготовить миграции отдельной тестовой БД и закрыть её пул после проверки."""
    dsn = os.environ.get("LKS_T53_TEST_DSN", "")
    if not dsn:
        pytest.skip("Нужна отдельная тестовая PostgreSQL в LKS_T53_TEST_DSN")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        pytest.fail("Разрешена только отдельная PostgreSQL база с именем *_test")
    await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=BACKEND,
        env=os.environ | {"APP_ENV": "dev", "LKS_DB_DSN": dsn},
        check=True,
    )
    engine = create_async_engine(dsn)
    try:
        yield engine
    finally:
        await engine.dispose()


async def test_local_scale_not_sent_to_tandem(grading_scale_engine: AsyncEngine) -> None:
    """Сохранить шаблон без события очереди в отдельной тестовой базе."""
    engine = grading_scale_engine
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    scale_id = None
    try:
        async with sessions() as session:
            created = await GradingScaleRepository(session).create_local(
                GradingScaleCreate(name="Тестовая локальная шкала", values=["2", "3"])
            )
            scale_id = created.id
        async with engine.connect() as connection:
            assert (
                await connection.scalar(
                    text("SELECT count(*) FROM education.grading_scale WHERE id = :id"), {"id": scale_id}
                )
                == 1
            )
            assert (
                await connection.scalar(
                    text(
                        "SELECT count(*) FROM education.tandem_outbox WHERE source_table = 'grading_scale' "
                        "AND record_id = :id"
                    ),
                    {"id": str(scale_id)},
                )
                == 0
            )
    finally:
        if scale_id is not None:
            async with engine.begin() as connection:
                await connection.execute(text("SET LOCAL lks.tandem_capture = 'off'"))
                await connection.execute(
                    text("DELETE FROM education.grading_scale WHERE id = :id"), {"id": scale_id}
                )


@pytest.mark.parametrize(
    ("payload", "field"),
    [
        ({"name": "Шка\x00ла", "values": ["3"]}, "body.name"),
        ({"name": "Шкала", "values": ["\x00"]}, "body.values.0"),
        ({"name": "Шкала", "values": ["\x00"], "pass_value": "\x00"}, "body.pass_value"),
        (
            {"name": "Шкала", "values": ["\x00"], "brs_thresholds": [{"min_points": 0, "grade": "\x00"}]},
            "body.brs_thresholds.0.grade",
        ),
    ],
)
async def test_local_scale_rejects_nul_before_write(
    grading_scale_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch, payload: dict, field: str
) -> None:
    """Отклонить NUL через HTTP без новых строк шкалы или исходящей очереди."""
    engine = grading_scale_engine
    monkeypatch.setattr(app.state, "db_sessions", async_sessionmaker(engine), raising=False)
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User("test", "test", ("methodist",))
    )
    counts = text(
        "SELECT (SELECT count(*) FROM education.grading_scale), "
        "(SELECT count(*) FROM education.tandem_outbox WHERE source_table = 'grading_scale')"
    )
    async with engine.connect() as connection:
        before = (await connection.execute(counts)).one()
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as client:
        response = await client.post("/api/v1/grading-scales", json=payload)
    assert response.status_code == 400, response.text
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["code"] == "validation_error"
    assert field in {error["field"] for error in response.json()["errors"]}
    async with engine.connect() as connection:
        assert (await connection.execute(counts)).one() == before


async def test_local_scale_preserves_unicode(
    grading_scale_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Сохранить Unicode во всех строках шаблона через настоящий HTTP-путь."""
    engine = grading_scale_engine
    monkeypatch.setattr(
        app.state, "db_sessions", async_sessionmaker(engine, expire_on_commit=False), raising=False
    )
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: User("test", "test", ("admin",)))
    payload = {
        "name": f"Шкала 中文 🎓 {uuid4()}",
        "values": ["Незачёт", "Зачёт ✅"],
        "pass_value": "Зачёт ✅",
        "brs_thresholds": [{"min_points": 60, "grade": "Зачёт ✅"}],
    }
    scale_id = None
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/api/v1/grading-scales", json=payload)
        assert response.status_code == 201, response.text
        scale_id = UUID(response.json()["id"])
        assert response.json() == payload | {"id": str(scale_id)}
        async with engine.connect() as connection:
            saved = (
                (
                    await connection.execute(
                        text(
                            'SELECT name, "values", pass_value, brs_thresholds '
                            "FROM education.grading_scale WHERE id = :id"
                        ),
                        {"id": scale_id},
                    )
                )
                .mappings()
                .one()
            )
            assert dict(saved) == payload
            assert (
                await connection.scalar(
                    text(
                        "SELECT count(*) FROM education.tandem_outbox "
                        "WHERE source_table = 'grading_scale' AND record_id = :id"
                    ),
                    {"id": str(scale_id)},
                )
                == 0
            )
    finally:
        if scale_id is not None:
            async with engine.begin() as connection:
                await connection.execute(text("SET LOCAL lks.tandem_capture = 'off'"))
                await connection.execute(
                    text("DELETE FROM education.grading_scale WHERE id = :id"), {"id": scale_id}
                )
