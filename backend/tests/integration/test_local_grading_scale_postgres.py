"""Проверка локального шаблона и очереди Тандема в тестовой PostgreSQL."""

import os

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.repositories.grading_scale_repository import GradingScaleRepository
from app.schemas.dictionaries import GradingScaleCreate

pytestmark = pytest.mark.integration


async def test_local_scale_not_sent_to_tandem() -> None:
    """Сохранить шаблон без события очереди в отдельной тестовой базе."""
    dsn = os.environ.get("LKS_T53_TEST_DSN", "")
    if not dsn:
        pytest.skip("Нужна отдельная тестовая PostgreSQL в LKS_T53_TEST_DSN")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        pytest.fail("Разрешена только отдельная PostgreSQL база с именем *_test")
    engine = create_async_engine(dsn)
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
        await engine.dispose()
