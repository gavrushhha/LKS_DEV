"""Модульные тесты скриптов синхронизации и обновления расписания."""

import asyncio
import sys
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.schedule_cache import ScheduleCache
from app.models.schedule_snapshot import ActiveScheduleSnapshot, ScheduleSnapshot
from app.services.schedule_dictionary import DictionarySyncProgress
from scripts import refresh_schedule, sync_all_schedule, sync_dictionaries, sync_schedule
from scripts._common import validate_lks_write_dsn


def _fake_session_factory() -> tuple[Any, list[MagicMock]]:
    """Создать фабрику асинхронных сессий с фиксацией открытия и закрытия."""
    created: list[MagicMock] = []

    def factory() -> Any:
        session = MagicMock()
        session.closed = False
        session.scalar = AsyncMock(return_value=None)
        session.execute = AsyncMock()

        @asynccontextmanager
        async def begin_ctx() -> Any:
            yield

        session.begin = begin_ctx

        @asynccontextmanager
        async def session_ctx() -> Any:
            try:
                yield session
            finally:
                session.closed = True

        created.append(session)
        return session_ctx()

    return factory, created


def _patch_client_and_engine(monkeypatch: pytest.MonkeyPatch, module: Any) -> tuple[MagicMock, MagicMock]:
    """Подменить движок БД и клиент Тандема в модуле скрипта."""
    engine = MagicMock()
    engine.dispose = AsyncMock()
    monkeypatch.setattr(module, "create_async_engine", MagicMock(return_value=engine))

    client = MagicMock()
    client.connect = AsyncMock()
    client.close = AsyncMock()
    monkeypatch.setattr(module, "TandemClient", MagicMock(return_value=client))
    if hasattr(module, "create_schedule_cache_redis"):
        redis = MagicMock()
        redis.eval = AsyncMock()
        redis.aclose = AsyncMock()
        monkeypatch.setattr(module, "create_schedule_cache_redis", MagicMock(return_value=redis))
        engine.cache_redis = redis
    return engine, client


@pytest.mark.parametrize(
    "bad_dsn",
    [
        "",
        "   ",
        "postgresql+asyncpg://user@localhost/unisirius",
        "postgresql+asyncpg://user@localhost/nsisirius",
        "postgresql+asyncpg://user@localhost/UNISIRIUS",
    ],
)
def test_validate_lks_write_dsn_rejects_empty_and_tandem(bad_dsn: str) -> None:
    """Отклонить пустой DSN и целевые базы Тандема."""
    with pytest.raises(ValueError, match="отдельная БД ЛКС"):
        validate_lks_write_dsn(bad_dsn)


def test_validate_lks_write_dsn_accepts_lks() -> None:
    """Разрешить корректный DSN отдельной базы ЛКС."""
    dsn = "postgresql+asyncpg://lks:lks@localhost:5432/lks"
    assert validate_lks_write_dsn(dsn) == dsn


@pytest.mark.parametrize("database", ["", "unisirius", "nsisirius", "UNISIRIUS"])
def test_scripts_reject_tandem_target(monkeypatch: pytest.MonkeyPatch, database: str) -> None:
    """Скрипты отказываются записывать в базы Тандема до открытия соединения."""
    dsn = "" if not database else f"postgresql+asyncpg://user@localhost/{database}"
    monkeypatch.setattr(settings, "lks_db_dsn", SecretStr(dsn))
    calls = (
        lambda: sync_all_schedule._sync(),
        lambda: sync_dictionaries._sync(),
        lambda: sync_schedule._sync("group", 1, date(2026, 12, 7), date(2026, 12, 7)),
        lambda: refresh_schedule.refresh_schedule_once(),
        lambda: refresh_schedule.refresh_bells_once(),
    )
    for call in calls:
        with pytest.raises(ValueError):
            asyncio.run(call())


@pytest.mark.parametrize(
    ("module", "argv", "target_attr", "expected_args"),
    [
        (refresh_schedule, ["refresh_schedule.py", "--interval", "120"], "run_forever", (120,)),
        (refresh_schedule, ["refresh_schedule.py", "--bells-once"], "refresh_bells_once", ()),
        (sync_all_schedule, ["sync_all_schedule.py", "--resume"], "_sync", ()),
        (sync_dictionaries, ["sync_dictionaries.py"], "_sync", ()),
        (
            sync_schedule,
            ["sync_schedule.py", "group", "7", "2026-12-07", "2026-12-08"],
            "_sync",
            ("group", 7, date(2026, 12, 7), date(2026, 12, 8)),
        ),
    ],
)
def test_script_main_configures_logging_and_runs_entrypoint(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    argv: list[str],
    target_attr: str,
    expected_args: tuple[Any, ...],
) -> None:
    """Вызвать configure_logging(settings.log_level) и запустить асинхронную точку входа."""
    configure_mock = MagicMock()
    entry_mock = AsyncMock()
    monkeypatch.setattr(module, "configure_logging", configure_mock)
    monkeypatch.setattr(module, target_attr, entry_mock)
    monkeypatch.setattr(sys, "argv", argv)

    module.main()

    configure_mock.assert_called_once_with(settings.log_level)
    if module is sync_all_schedule:
        entry_mock.assert_awaited_once_with(resume=True)
    else:
        entry_mock.assert_awaited_once_with(*expected_args)


async def test_sync_all_schedule_opens_session_per_period_and_supports_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Открывать отдельную сессию на каждый период и пропускать готовые периоды при resume=True."""
    monkeypatch.setattr(settings, "lks_db_dsn", SecretStr("postgresql+asyncpg://lks:lks@localhost:5432/lks"))
    engine, client = _patch_client_and_engine(monkeypatch, sync_all_schedule)
    factory, created_sessions = _fake_session_factory()
    monkeypatch.setattr(sync_all_schedule, "async_sessionmaker", lambda *_args, **_kwargs: factory)

    reader = MagicMock()
    reader.fetch_bounds = AsyncMock(return_value=(date(2026, 9, 1), date(2026, 12, 10)))
    monkeypatch.setattr(sync_all_schedule, "TandemScheduleReader", MagicMock(return_value=reader))
    sync_mock = AsyncMock(return_value="snap-id")
    monkeypatch.setattr(sync_all_schedule, "sync_all_schedule_snapshot", sync_mock)

    await sync_all_schedule._sync(resume=False)

    assert len(created_sessions) == 2
    assert all(session.closed for session in created_sessions)
    assert sync_mock.await_count == 2
    first_call, second_call = sync_mock.await_args_list
    assert first_call.args[1] is created_sessions[0]
    assert first_call.args[2:] == (date(2026, 9, 10), date(2026, 12, 10))
    assert second_call.args[1] is created_sessions[1]
    assert second_call.args[2:] == (date(2026, 9, 1), date(2026, 9, 9))
    assert first_call.args[1] is not second_call.args[1]

    # Повторный запуск с resume=True пропускает первый период, уже имеющий активный снимок.
    factory_resume, resume_sessions = _fake_session_factory()
    monkeypatch.setattr(sync_all_schedule, "async_sessionmaker", lambda *_args, **_kwargs: factory_resume)
    sync_mock.reset_mock()

    original_factory = factory_resume

    def resume_factory() -> Any:
        ctx = original_factory()
        if len(resume_sessions) == 1:
            resume_sessions[0].scalar = AsyncMock(return_value=uuid4())
        return ctx

    monkeypatch.setattr(sync_all_schedule, "async_sessionmaker", lambda *_args, **_kwargs: resume_factory)

    await sync_all_schedule._sync(resume=True)

    assert len(resume_sessions) == 2
    assert all(session.closed for session in resume_sessions)
    sync_mock.assert_awaited_once_with(
        reader, resume_sessions[1], date(2026, 9, 1), date(2026, 9, 9), cache=ANY, status_store=ANY
    )
    assert isinstance(sync_mock.await_args.kwargs["cache"], ScheduleCache)
    assert engine.cache_redis.aclose.await_count == 2
    assert client.close.await_count == 2
    assert engine.dispose.await_count == 2


async def test_sync_all_schedule_raises_when_no_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сообщить об отсутствии актуального расписания и освободить ресурсы."""
    monkeypatch.setattr(settings, "lks_db_dsn", SecretStr("postgresql+asyncpg://lks:lks@localhost:5432/lks"))
    engine, client = _patch_client_and_engine(monkeypatch, sync_all_schedule)
    reader = MagicMock()
    reader.fetch_bounds = AsyncMock(return_value=None)
    monkeypatch.setattr(sync_all_schedule, "TandemScheduleReader", MagicMock(return_value=reader))

    with pytest.raises(ValueError, match="нет актуального расписания"):
        await sync_all_schedule._sync()

    client.close.assert_awaited_once()
    engine.dispose.assert_awaited_once()


@pytest.mark.parametrize("module", [refresh_schedule, sync_all_schedule])
async def test_sync_connect_failure_is_recorded(monkeypatch: pytest.MonkeyPatch, module: Any) -> None:
    engine, client = _patch_client_and_engine(monkeypatch, module)
    factory, created = _fake_session_factory()
    monkeypatch.setattr(module, "async_sessionmaker", lambda *_args, **_kwargs: factory)
    # Обновление читает список областей до подключения к источнику.
    if module is refresh_schedule:
        result = MagicMock()
        result.scalars.return_value = []

        def sessions() -> Any:
            context = factory()
            created[-1].execute.return_value = result
            return context

        monkeypatch.setattr(module, "async_sessionmaker", lambda *_a, **_kw: sessions)
    client.connect.side_effect = ConnectionError("Секретные детали подключения")
    with pytest.raises(ConnectionError):
        if module is refresh_schedule:
            await module.refresh_schedule_once()
        else:
            await module._sync()
    events = engine.cache_redis.eval.await_args_list
    assert [call.args[3] for call in events] == ["attempt", "failure"]
    assert events[-1].args[5] == "Синхронизация общего расписания не завершена"


async def test_sync_dictionaries_iterates_all_kinds_and_cursors(monkeypatch: pytest.MonkeyPatch) -> None:
    """Обойти все 4 справочника и пройти все страницы по курсору."""
    monkeypatch.setattr(settings, "lks_db_dsn", SecretStr("postgresql+asyncpg://lks:lks@localhost:5432/lks"))
    engine, client = _patch_client_and_engine(monkeypatch, sync_dictionaries)
    factory, created_sessions = _fake_session_factory()
    monkeypatch.setattr(sync_dictionaries, "async_sessionmaker", lambda *_args, **_kwargs: factory)

    reader = MagicMock()
    monkeypatch.setattr(sync_dictionaries, "TandemDictionaryReader", MagicMock(return_value=reader))
    batch_mock = AsyncMock(
        side_effect=[
            DictionarySyncProgress(pages=10, records=2000, next_after_id=2000, complete=False),
            DictionarySyncProgress(pages=1, records=5, next_after_id=None, complete=True),
            DictionarySyncProgress(pages=1, records=10, next_after_id=None, complete=True),
            DictionarySyncProgress(pages=1, records=15, next_after_id=None, complete=True),
            DictionarySyncProgress(pages=1, records=20, next_after_id=None, complete=True),
        ]
    )
    monkeypatch.setattr(sync_dictionaries, "sync_dictionary_batch", batch_mock)

    await sync_dictionaries._sync()

    assert len(created_sessions) == 1
    assert created_sessions[0].closed
    calls = [(call.args[2], call.kwargs["after_id"]) for call in batch_mock.await_args_list]
    assert calls == [
        ("group", None),
        ("group", 2000),
        ("teacher", None),
        ("room", None),
        ("discipline", None),
    ]
    client.close.assert_awaited_once()
    engine.dispose.assert_awaited_once()


async def test_sync_dictionaries_raises_on_missing_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отклонить незавершённую пачку без курсора продолжения."""
    monkeypatch.setattr(settings, "lks_db_dsn", SecretStr("postgresql+asyncpg://lks:lks@localhost:5432/lks"))
    engine, client = _patch_client_and_engine(monkeypatch, sync_dictionaries)
    factory, _ = _fake_session_factory()
    monkeypatch.setattr(sync_dictionaries, "async_sessionmaker", lambda *_args, **_kwargs: factory)
    monkeypatch.setattr(sync_dictionaries, "TandemDictionaryReader", MagicMock())
    monkeypatch.setattr(
        sync_dictionaries,
        "sync_dictionary_batch",
        AsyncMock(
            return_value=DictionarySyncProgress(pages=10, records=2000, next_after_id=None, complete=False)
        ),
    )

    with pytest.raises(ValueError, match="курсор"):
        await sync_dictionaries._sync()

    client.close.assert_awaited_once()
    engine.dispose.assert_awaited_once()


async def test_sync_schedule_calls_snapshot_sync_with_parsed_args(monkeypatch: pytest.MonkeyPatch) -> None:
    """Передать разобранные аргументы в sync_schedule_snapshot."""
    monkeypatch.setattr(settings, "lks_db_dsn", SecretStr("postgresql+asyncpg://lks:lks@localhost:5432/lks"))
    engine, client = _patch_client_and_engine(monkeypatch, sync_schedule)
    factory, created_sessions = _fake_session_factory()
    monkeypatch.setattr(sync_schedule, "async_sessionmaker", lambda *_args, **_kwargs: factory)

    reader = MagicMock()
    monkeypatch.setattr(sync_schedule, "TandemScheduleReader", MagicMock(return_value=reader))
    sync_mock = AsyncMock(return_value="snap-42")
    monkeypatch.setattr(sync_schedule, "sync_schedule_snapshot", sync_mock)

    await sync_schedule._sync("group", 42, date(2026, 12, 7), date(2026, 12, 14))

    sync_mock.assert_awaited_once_with(
        reader, created_sessions[0], "group", 42, date(2026, 12, 7), date(2026, 12, 14), cache=ANY
    )
    assert created_sessions[0].closed
    client.connect.assert_awaited_once()
    client.close.assert_awaited_once()
    engine.dispose.assert_awaited_once()
    assert isinstance(sync_mock.await_args.kwargs["cache"], ScheduleCache)
    engine.cache_redis.aclose.assert_awaited_once()


async def test_refresh_schedule_once_updates_existing_active_periods(monkeypatch: pytest.MonkeyPatch) -> None:
    """Обновить текущие общие и личные снимки, сохранив исторические."""
    monkeypatch.setattr(settings, "lks_db_dsn", SecretStr("postgresql+asyncpg://lks:lks@localhost:5432/lks"))
    engine, client = _patch_client_and_engine(monkeypatch, refresh_schedule)
    today = datetime.now(UTC).date()
    current_start = today
    current_end = today + timedelta(days=10)
    past_start = today - timedelta(days=30)
    past_end = today - timedelta(days=10)

    factory, created_sessions = _fake_session_factory()

    def session_factory_with_scopes() -> Any:
        ctx = factory()
        if len(created_sessions) == 1:
            result = MagicMock()
            result.scalars.return_value = [
                f"all:{past_start.isoformat()}:{past_end.isoformat()}",
                f"group:1:{current_start.isoformat()}:{current_end.isoformat()}",
                f"all:{current_start.isoformat()}:{current_end.isoformat()}",
                f"student:77:{current_start.isoformat()}:{current_end.isoformat()}",
                f"student:78:{past_start.isoformat()}:{past_end.isoformat()}",
                f"student:077:{current_start.isoformat()}:{current_end.isoformat()}",
            ]
            created_sessions[0].execute = AsyncMock(return_value=result)
        return ctx

    monkeypatch.setattr(
        refresh_schedule, "async_sessionmaker", lambda *_args, **_kwargs: session_factory_with_scopes
    )
    reader = MagicMock()
    reader.fetch_bounds = AsyncMock(return_value=(current_start, current_end + timedelta(days=5)))
    monkeypatch.setattr(refresh_schedule, "TandemScheduleReader", MagicMock(return_value=reader))
    sync_mock = AsyncMock(return_value="snap")
    personal_mock = AsyncMock(return_value="personal")
    delete_mock = AsyncMock()
    monkeypatch.setattr(refresh_schedule, "sync_all_schedule_snapshot", sync_mock)
    monkeypatch.setattr(refresh_schedule, "sync_schedule_snapshot", personal_mock)
    monkeypatch.setattr(refresh_schedule, "delete_old_snapshots", delete_mock)

    count = await refresh_schedule.refresh_schedule_once()

    assert count == 3
    reader.fetch_bounds.assert_awaited_once()
    assert sync_mock.await_args_list[0].args == (reader, created_sessions[1], current_start, current_end)
    assert sync_mock.await_args_list[1].args == (
        reader,
        created_sessions[2],
        current_end + timedelta(days=1),
        current_end + timedelta(days=5),
    )
    personal_mock.assert_awaited_once()
    assert personal_mock.await_args.args == (
        reader,
        created_sessions[3],
        "student",
        77,
        current_start,
        current_end,
    )
    assert isinstance(personal_mock.await_args.kwargs["cache"], ScheduleCache)
    delete_mock.assert_awaited_once()
    assert all(session.closed for session in created_sessions)
    client.close.assert_awaited_once()
    engine.dispose.assert_awaited_once()


async def test_refresh_schedule_once_bootstraps_empty_db_from_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    """При пустой БД инициализировать текущие и будущие периоды через fetch_bounds()."""
    monkeypatch.setattr(settings, "lks_db_dsn", SecretStr("postgresql+asyncpg://lks:lks@localhost:5432/lks"))
    engine, client = _patch_client_and_engine(monkeypatch, refresh_schedule)
    today = datetime.now(UTC).date()
    cutoff = today - timedelta(days=1)
    end_bound = cutoff + timedelta(days=settings.allowed_period_days)

    factory, created_sessions = _fake_session_factory()

    def empty_scopes_factory() -> Any:
        ctx = factory()
        if len(created_sessions) == 1:
            result = MagicMock()
            result.scalars.return_value = []
            created_sessions[0].execute = AsyncMock(return_value=result)
        return ctx

    monkeypatch.setattr(
        refresh_schedule, "async_sessionmaker", lambda *_args, **_kwargs: empty_scopes_factory
    )
    reader = MagicMock()
    reader.fetch_bounds = AsyncMock(return_value=(today - timedelta(days=30), end_bound))
    monkeypatch.setattr(refresh_schedule, "TandemScheduleReader", MagicMock(return_value=reader))
    sync_mock = AsyncMock(return_value="snap")
    delete_mock = AsyncMock()
    monkeypatch.setattr(refresh_schedule, "sync_all_schedule_snapshot", sync_mock)
    monkeypatch.setattr(refresh_schedule, "delete_old_snapshots", delete_mock)

    count = await refresh_schedule.refresh_schedule_once()

    assert count == 2
    reader.fetch_bounds.assert_awaited_once()
    first_expected_end = cutoff + timedelta(days=settings.allowed_period_days - 1)
    assert sync_mock.await_args_list[0].args == (reader, created_sessions[1], cutoff, first_expected_end)
    assert sync_mock.await_args_list[1].args == (
        reader,
        created_sessions[2],
        first_expected_end + timedelta(days=1),
        end_bound,
    )
    delete_mock.assert_awaited_once()
    assert all(session.closed for session in created_sessions)
    client.close.assert_awaited_once()
    engine.dispose.assert_awaited_once()


async def test_refresh_schedule_once_returns_zero_when_no_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    """Вернуть 0 и залогировать schedule_refresh_no_bounds, если границ расписания нет."""
    monkeypatch.setattr(settings, "lks_db_dsn", SecretStr("postgresql+asyncpg://lks:lks@localhost:5432/lks"))
    engine, client = _patch_client_and_engine(monkeypatch, refresh_schedule)
    factory, created_sessions = _fake_session_factory()

    def empty_scopes_factory() -> Any:
        ctx = factory()
        if len(created_sessions) == 1:
            result = MagicMock()
            result.scalars.return_value = []
            created_sessions[0].execute = AsyncMock(return_value=result)
        return ctx

    monkeypatch.setattr(
        refresh_schedule, "async_sessionmaker", lambda *_args, **_kwargs: empty_scopes_factory
    )
    reader = MagicMock()
    reader.fetch_bounds = AsyncMock(return_value=None)
    monkeypatch.setattr(refresh_schedule, "TandemScheduleReader", MagicMock(return_value=reader))
    logger_mock = MagicMock()
    monkeypatch.setattr(refresh_schedule, "logger", logger_mock)
    sync_mock = AsyncMock()
    monkeypatch.setattr(refresh_schedule, "sync_all_schedule_snapshot", sync_mock)

    count = await refresh_schedule.refresh_schedule_once()

    assert count == 0
    sync_mock.assert_not_called()
    logger_mock.info.assert_called_once_with("schedule_refresh_no_bounds")
    client.close.assert_awaited_once()
    engine.dispose.assert_awaited_once()


async def test_refresh_schedule_once_returns_zero_when_bounds_before_cutoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Вернуть 0 и залогировать schedule_refresh_no_bounds, если все границы в прошлом."""
    monkeypatch.setattr(settings, "lks_db_dsn", SecretStr("postgresql+asyncpg://lks:lks@localhost:5432/lks"))
    engine, client = _patch_client_and_engine(monkeypatch, refresh_schedule)
    factory, created_sessions = _fake_session_factory()

    def empty_scopes_factory() -> Any:
        ctx = factory()
        if len(created_sessions) == 1:
            result = MagicMock()
            result.scalars.return_value = []
            created_sessions[0].execute = AsyncMock(return_value=result)
        return ctx

    monkeypatch.setattr(
        refresh_schedule, "async_sessionmaker", lambda *_args, **_kwargs: empty_scopes_factory
    )
    past = datetime.now(UTC).date() - timedelta(days=5)
    reader = MagicMock()
    reader.fetch_bounds = AsyncMock(return_value=(past - timedelta(days=10), past))
    monkeypatch.setattr(refresh_schedule, "TandemScheduleReader", MagicMock(return_value=reader))
    logger_mock = MagicMock()
    monkeypatch.setattr(refresh_schedule, "logger", logger_mock)
    sync_mock = AsyncMock()
    monkeypatch.setattr(refresh_schedule, "sync_all_schedule_snapshot", sync_mock)

    count = await refresh_schedule.refresh_schedule_once()

    assert count == 0
    sync_mock.assert_not_called()
    logger_mock.info.assert_called_once_with("schedule_refresh_no_bounds")
    client.close.assert_awaited_once()
    engine.dispose.assert_awaited_once()


async def test_refresh_schedule_once_validates_dsn_before_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    """Проверять DSN до создания движка БД."""
    monkeypatch.setattr(settings, "lks_db_dsn", SecretStr("postgresql+asyncpg://user@localhost/unisirius"))
    engine_factory = MagicMock()
    monkeypatch.setattr(refresh_schedule, "create_async_engine", engine_factory)

    with pytest.raises(ValueError, match="отдельная БД ЛКС"):
        await refresh_schedule.refresh_schedule_once()

    engine_factory.assert_not_called()


async def test_delete_old_snapshots_cleans_ready_failed_and_stuck_loading() -> None:
    """Удалить неактивные устаревшие снимки ready, failed и зависшие loading."""
    engine = create_engine("sqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(dbapi_connection: Any, _record: Any) -> None:
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    connection = engine.connect().execution_options(schema_translate_map={"education": None})
    try:
        ScheduleSnapshot.__table__.create(connection)
        ActiveScheduleSnapshot.__table__.create(connection)

        now = datetime.now(UTC)
        cutoff = now - timedelta(days=7)
        old_time = now - timedelta(days=8)
        fresh_time = now - timedelta(days=2)

        old_inactive_ready = uuid4()
        old_active_ready = uuid4()
        fresh_inactive_ready = uuid4()
        old_failed = uuid4()
        fresh_failed = uuid4()
        old_stuck_loading = uuid4()
        fresh_loading = uuid4()

        with Session(bind=connection) as db:
            db.add_all(
                [
                    ScheduleSnapshot(
                        id=old_inactive_ready,
                        scope="all:2026-12-01:2026-12-01",
                        status="ready",
                        started_at=old_time,
                        completed_at=old_time,
                    ),
                    ScheduleSnapshot(
                        id=old_active_ready,
                        scope="all:2026-12-02:2026-12-02",
                        status="ready",
                        started_at=old_time,
                        completed_at=old_time,
                    ),
                    ScheduleSnapshot(
                        id=fresh_inactive_ready,
                        scope="all:2026-12-03:2026-12-03",
                        status="ready",
                        started_at=fresh_time,
                        completed_at=fresh_time,
                    ),
                    ScheduleSnapshot(
                        id=old_failed,
                        scope="all:2026-12-04:2026-12-04",
                        status="failed",
                        started_at=old_time,
                    ),
                    ScheduleSnapshot(
                        id=fresh_failed,
                        scope="all:2026-12-05:2026-12-05",
                        status="failed",
                        started_at=fresh_time,
                    ),
                    ScheduleSnapshot(
                        id=old_stuck_loading,
                        scope="all:2026-12-06:2026-12-06",
                        status="loading",
                        started_at=old_time,
                    ),
                    ScheduleSnapshot(
                        id=fresh_loading,
                        scope="all:2026-12-07:2026-12-07",
                        status="loading",
                        started_at=fresh_time,
                    ),
                ]
            )
            db.flush()
            db.add(ActiveScheduleSnapshot(scope="all:2026-12-02:2026-12-02", snapshot_id=old_active_ready))
            db.commit()

            class AsyncSessionAdapter:
                async def execute(self, statement: Any) -> Any:
                    return db.execute(statement)

            await refresh_schedule.delete_old_snapshots(AsyncSessionAdapter(), cutoff)  # type: ignore[arg-type]
            db.commit()

            remaining = set(db.scalars(select(ScheduleSnapshot.id)).all())
            assert remaining == {
                old_active_ready,
                fresh_inactive_ready,
                fresh_failed,
                fresh_loading,
            }
    finally:
        connection.close()
        engine.dispose()


async def test_run_forever_rejects_short_interval() -> None:
    """Отклонить интервал обновления меньше 60 секунд."""
    with pytest.raises(ValueError, match="не меньше 60"):
        await refresh_schedule.run_forever(59)


async def test_concurrent_refreshes_share_tandem_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """При минимуме шесть соединений на пул оба цикла должны использовать один клиент."""
    monkeypatch.setattr(settings, "tandem_pool_min", 6)
    monkeypatch.setattr(settings, "tandem_pool_max", 10)
    _, client = _patch_client_and_engine(monkeypatch, refresh_schedule)
    entered = asyncio.Event()
    resume = asyncio.Event()

    async def lessons(shared):
        assert shared is client
        entered.set()
        await resume.wait()
        return 0

    monkeypatch.setattr(refresh_schedule, "_refresh_schedule", lessons)
    bells = AsyncMock()
    monkeypatch.setattr(refresh_schedule, "sync_bells", bells)
    pending = asyncio.create_task(refresh_schedule.refresh_schedule_once())
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        await refresh_schedule.refresh_bells_once()
        assert bells.await_args.args[0] is client
        refresh_schedule.TandemClient.assert_called_once()
        client.close.assert_not_awaited()
    finally:
        resume.set()
        await pending
    client.close.assert_awaited_once()


async def test_run_forever_logs_and_propagates_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Логировать завершение/сбой и пробрасывать CancelledError для остановки цикла."""
    monkeypatch.setattr(refresh_schedule, "_refresh_bells", AsyncMock())
    once_mock = AsyncMock(side_effect=[2, RuntimeError("boom")])
    sleep_mock = AsyncMock(side_effect=[None, asyncio.CancelledError()])
    logger_mock = MagicMock()
    monkeypatch.setattr(refresh_schedule, "refresh_schedule_once", once_mock)
    monkeypatch.setattr(refresh_schedule.asyncio, "sleep", sleep_mock)
    monkeypatch.setattr(refresh_schedule, "logger", logger_mock)

    with pytest.raises(asyncio.CancelledError):
        await refresh_schedule.run_forever(60)

    logger_mock.info.assert_called_once_with("schedule_refresh_completed", periods_count=2)
    logger_mock.warning.assert_called_once_with("schedule_refresh_failed", error_type="RuntimeError")
