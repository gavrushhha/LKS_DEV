"""Сквозная проверка API, снимков Т2, PostgreSQL и Redis."""

import asyncio
import os
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import delete, event
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.core.deps import User, get_current_user
from app.core.schedule_cache import ScheduleCache
from app.core.schedule_cache_keys import build_schedule_cache_key, build_schedule_entry_cache_key
from app.main import app, lifespan
from app.models.base import Base
from app.models.schedule_dictionary import ScheduleDiscipline, ScheduleGroup, ScheduleRoom, ScheduleTeacher
from app.models.schedule_snapshot import (
    ActiveScheduleSnapshot,
    BellCatalog,
    ScheduleSnapshot,
    SnapshotEntryAcademicGroup,
    SnapshotEntryDiscipline,
    SnapshotEntryRoom,
    SnapshotEntryStudyGroup,
    SnapshotEntryTeacher,
    SnapshotScheduleEntry,
)
from app.services.bell_schedule_service import BellCache, BellScheduleService, LksBellScheduleSource
from app.services.bell_sync import sync_bells
from app.services.snapshot_sync import _entry, _write_snapshot, sync_schedule_snapshot

START, END = date(2040, 11, 30), date(2040, 12, 2)
SCOPE = "all:2040-11-01:2040-12-31"
GROUP = "990010"
PARAMS = {"date_from": START.isoformat(), "date_to": END.isoformat(), "group_id": GROUP}
HEADERS = {"Authorization": "Bearer local-integration-test"}
BACKEND_DIR = Path(__file__).resolve().parents[2]
T2_TABLES = [
    model.__table__
    for model in (
        ScheduleSnapshot,
        ActiveScheduleSnapshot,
        SnapshotScheduleEntry,
        SnapshotEntryAcademicGroup,
        SnapshotEntryDiscipline,
        SnapshotEntryRoom,
        SnapshotEntryStudyGroup,
        SnapshotEntryTeacher,
        ScheduleGroup,
        ScheduleTeacher,
        ScheduleRoom,
        ScheduleDiscipline,
    )
]


def source_row(entry_id, day, pair_number=1):
    """Создать ответ источника Т2 для публикации в отдельной тестовой БД."""
    return {
        "id": entry_id,
        "date_p": day,
        "bellentrynumber_p": pair_number,
        "starttime_p": 540,
        "endtime_p": 630,
        "sysupdatedate_p": None,
        "activity_p": "Математика",
        "place_p": "101",
        "pps_p": "Иванов",
        "students_p": "ИОП-ИТ-24/1",
        "teacher_ids": [990020],
        "room_ids": [990030],
        "study_group_ids": [],
        "discipline_ids": [990040],
        "academic_group_ids": [int(GROUP)],
        "week_alternation_codes": ["2"],
        "lesson_type_codes": ["alt.lectures"],
    }


def write_t2_snapshot(session, db_schema="education"):
    """Создать данные через штатную функцию публикации снимков Т2."""
    rows, links = [], []
    for entry_id, day in ((990100, START), (990101, date(2040, 12, 1)), (990102, END)):
        row = source_row(entry_id, day)
        rows.append(_entry(row, datetime.now(UTC)))
        links.extend(
            (str(entry_id), kind, source_id)
            for kind, source_id in (
                ("academic_group", GROUP),
                ("teacher", "990020"),
                ("room", "990030"),
                ("discipline", "990040"),
            )
        )
    if db_schema == "education":
        return _write_snapshot(session, SCOPE, rows, links)
    # Проверяем чтение старого размещения, а не перенос писателя Т2 в public.
    snapshot_id = uuid4()
    now = datetime.now(UTC)
    session.add(
        ScheduleSnapshot(id=snapshot_id, scope=SCOPE, status="ready", started_at=now, completed_at=now)
    )
    session.flush()
    for row in rows:
        row.snapshot_id = snapshot_id
    session.add_all(rows)
    session.flush()
    models = {
        "academic_group": (SnapshotEntryAcademicGroup, "group_id"),
        "teacher": (SnapshotEntryTeacher, "teacher_id"),
        "room": (SnapshotEntryRoom, "room_id"),
        "discipline": (SnapshotEntryDiscipline, "discipline_id"),
    }
    for entry_id, kind, source_id in links:
        model, column = models[kind]
        session.add(model(snapshot_id=snapshot_id, entry_id=entry_id, **{column: source_id}))
    session.add(ActiveScheduleSnapshot(scope=SCOPE, snapshot_id=snapshot_id))
    session.flush()
    return str(snapshot_id)


async def _check_bell_rollback(source, cache, client, url, expected):
    """Сохранить резерв и статус при отказе записи после смены поколения Redis."""
    original = await cache.load(backup=True)

    def reject_update(_connection, _cursor, statement, _parameters, _context, _executemany):
        if statement.startswith("UPDATE education.bell_catalog"):
            raise SQLAlchemyError("Тестовый отказ записи публикации")

    source.fetch.return_value = []
    event.listen(app.state.db.sync_engine, "before_cursor_execute", reject_update)
    try:
        with pytest.raises(SQLAlchemyError, match="Тестовый отказ"):
            await sync_bells(source, app.state.db_sessions, cache)
    finally:
        event.remove(app.state.db.sync_engine, "before_cursor_execute", reject_update)
    async with app.state.db_sessions() as session:
        assert (await session.get(BellCatalog, 1)).revision == original.revision
    assert (await cache.load(backup=True)).revision == original.revision
    for _ in range(2):
        response = await client.get(url, headers=HEADERS)
        assert response.headers["X-Data-Stale"] == "true" and response.json() == expected
        await app.state.redis.delete(cache.key)
    assert (await cache.load(backup=True)).is_stale


async def _check_interrupted_publication(cache, client, url, expected):
    """При аварийном выходе после смены маркера восстановить статус по зафиксированной строке."""
    async with app.state.db_sessions() as session:
        row = await session.get(BellCatalog, 1, with_for_update=True)
        previous = row.revision
        row.revision = uuid4()
        await cache.invalidate(row.revision)
        # Имитируем разрыв подключения без выполнения обработчика ошибки загрузчика.
        await session.rollback()
    assert await cache.load(backup=True) is None
    for _ in range(2):
        response = await client.get(url, headers=HEADERS)
        assert response.headers["X-Data-Stale"] == "true" and response.json() == expected
    recovered = await cache.load(backup=True)
    assert recovered.revision == previous and recovered.is_stale


async def _check_bell_race(source, cache, monkeypatch):
    """Не возвращать отключённую сетку из запоздавшего GET после потери ключей Redis."""
    reader = BellScheduleService(LksBellScheduleSource(app.state.db_sessions), app.state.redis)
    await app.state.redis.delete(cache.key)
    started, resume = asyncio.Event(), asyncio.Event()
    save = reader.cache.save

    async def delay(result):
        started.set()
        await resume.wait()
        return await save(result)

    monkeypatch.setattr(reader.cache, "save", delay)
    pending = asyncio.create_task(reader.read())
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        source.fetch.return_value = []
        await sync_bells(source, app.state.db_sessions, cache)
        await app.state.redis.delete(cache.key, cache.backup, cache.revision)
    finally:
        resume.set()
        await pending
    assert (await cache.load(backup=True)).schedules == []
    failed = AsyncMock()
    failed.fetch_bells.side_effect = failed.confirm_bells.side_effect = ConnectionError()
    fallback = await BellScheduleService(failed, app.state.redis).read("55")
    assert fallback.is_stale and fallback.schedules == []


@pytest.mark.integration
@pytest.mark.parametrize("db_schema", ["education", "public"])
@pytest.mark.skipif(
    os.getenv("LKS_RUN_INTEGRATION") != "1" and not os.getenv("LKS_T3_TEST_DB_DSN"),
    reason="Нужны отдельные тестовые PostgreSQL и Redis",
)
async def test_schedule_from_t2_and_cache(monkeypatch, db_schema) -> None:
    """Проверить чтение Т2, попадания в кэш, страницы и отсутствие записи при GET."""
    dsn = os.getenv("LKS_T3_TEST_DB_DSN") or os.getenv("LKS_DB_DSN", "")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or (url.database or "").lower() in {"nsisirius", "unisirius"}:
        pytest.fail("Тест разрешён только для отдельной БД ЛКС, не для Тандема")
    env = os.environ.copy()
    env["LKS_DB_DSN"] = dsn
    await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=BACKEND_DIR,
        env=env,
        check=True,
    )
    monkeypatch.setattr(settings, "app_env", "dev")
    monkeypatch.setattr(settings, "schedule_mock_enabled", False)
    monkeypatch.setattr(settings, "tandem_mode", "snapshot")
    monkeypatch.setattr(settings, "schedule_db_schema", db_schema)
    monkeypatch.setattr(settings, "dictionary_db_schema", db_schema)
    monkeypatch.setattr(settings, "lks_db_dsn", SecretStr(dsn))
    monkeypatch.setattr(
        settings,
        "redis_dsn",
        SecretStr(os.getenv("LKS_T3_TEST_REDIS_URL", os.getenv("REDIS_DSN", "redis://127.0.0.1:6379/15"))),
    )
    key_parameters = {
        "user_id": "dev",
        "roles": ("methodist",),
        "access_scope": "lks:snapshot:all:v1",
        "date_from": START,
        "date_to": END,
        "group_id": GROUP,
    }
    keys = [build_schedule_cache_key(**key_parameters), build_schedule_cache_key(**key_parameters, limit=1)]
    snapshot_id = None
    snapshot_ids = []
    scopes = [SCOPE]
    statements = []
    bell_queries = []

    def record_sql(_connection, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement.lstrip().split()[0].upper())
        if "bell_catalog" in statement:
            bell_queries.append(statement)

    async with lifespan(app):
        assert app.state.db.pool is app.state.schedule_db_sessions.kw["bind"].pool
        if db_schema == "public":
            async with app.state.db.begin() as connection:
                await connection.run_sync(
                    lambda sync: Base.metadata.create_all(
                        sync.execution_options(schema_translate_map={"education": db_schema}),
                        tables=T2_TABLES,
                    )
                )
        async with app.state.schedule_db_sessions() as session, session.begin():
            session.add_all(
                [
                    ScheduleGroup(source_id=GROUP, title="ИОП-ИТ-24/1"),
                    ScheduleTeacher(source_id="990020", last_name="Иванов"),
                    ScheduleRoom(source_id="990030", number="101"),
                    ScheduleDiscipline(source_id="990040", title="Математика"),
                ]
            )
            snapshot_id = await session.run_sync(write_t2_snapshot, db_schema)
            snapshot_ids.append(UUID(snapshot_id))
        cache_bells = app.state.bell_schedule_service.cache
        source = AsyncMock()
        pair = {
            "id": 55,
            "title_p": "Закрытое название",
            "schedule_id": 55,
            "number_p": 1,
            "starttime_p": 525,
            "endtime_p": 605,
        }
        source.fetch.return_value = [pair, pair]
        async with app.state.db_sessions() as session:
            assert await session.get(BellCatalog, 1) is None, "Нужна пустая тестовая БД"
        await sync_bells(source, app.state.db_sessions, cache_bells)
        for key in [*keys, cache_bells.key]:
            await app.state.redis.delete(key)
        event.listen(app.state.db.sync_engine, "before_cursor_execute", record_sql)
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                first = await client.get("/api/v1/schedule", params=PARAMS, headers=HEADERS)
                assert first.status_code == 200, first.text
                latest = first
                assert first.json()["items"][0]["source"]["system"] == "tandem"
                assert first.json()["items"][0]["group"] == {"id": GROUP, "name": "ИОП-ИТ-24/1"}
                assert 0 < await app.state.redis.ttl(keys[0]) <= 60
                first_queries = len(statements)
                assert first_queries > 0
                conditional = await client.get(
                    "/api/v1/schedule",
                    params=PARAMS,
                    headers=HEADERS | {"If-None-Match": first.headers["ETag"]},
                )
                assert conditional.status_code == 304
                assert conditional.content == b""
                assert conditional.headers["ETag"] == first.headers["ETag"]
                assert len(statements) == first_queries
                for _ in range(9):
                    repeat = await client.get("/api/v1/schedule", params=PARAMS, headers=HEADERS)
                    assert repeat.status_code == 200 and repeat.json() == first.json()
                assert len(statements) == first_queries
                hits, misses = 9, 1
                for extra_filter in ({"teacher_id": "990020"}, {"room_id": "990030"}):
                    params = {"date_from": START.isoformat(), "date_to": END.isoformat(), **extra_filter}
                    keys.append(
                        build_schedule_cache_key(**(key_parameters | {"group_id": None} | extra_filter))
                    )
                    before_queries = len(statements)
                    loaded = await client.get("/api/v1/schedule", params=params, headers=HEADERS)
                    assert loaded.status_code == 200
                    assert len(statements) > before_queries
                    misses += 1
                    after_load = len(statements)
                    for _ in range(9):
                        cached = await client.get("/api/v1/schedule", params=params, headers=HEADERS)
                        assert cached.status_code == 200 and cached.json() == loaded.json()
                        hits += 1
                    assert len(statements) == after_load
                # Модель повторных просмотров группы, преподавателя и аудитории: 27/30 = 90%.
                assert hits / (hits + misses) >= 0.8
                page = await client.get("/api/v1/schedule", params=PARAMS | {"limit": "1"}, headers=HEADERS)
                assert page.status_code == 200
                cursor = page.json()["meta"]["next_cursor"]
                assert cursor
                second_key = build_schedule_cache_key(**key_parameters, limit=1, cursor=cursor)
                keys.append(second_key)
                second = await client.get(
                    "/api/v1/schedule", params=PARAMS | {"limit": "1", "cursor": cursor}, headers=HEADERS
                )
                assert second.status_code == 200
                assert second.json()["items"][0]["id"] != page.json()["items"][0]["id"]
                assert all(command == "SELECT" for command in statements)
                occupancy = await client.get(
                    "/api/v1/schedule/rooms/990030/occupancy",
                    params={"date": START.isoformat()},
                    headers=HEADERS,
                )
                assert occupancy.status_code == 200 and occupancy.json()["busy"]
                missing_room = await client.get(
                    "/api/v1/schedule/rooms/999999/occupancy",
                    params={"date": START.isoformat()},
                    headers=HEADERS,
                )
                assert missing_room.status_code == 404

                bells = await client.get("/api/v1/schedule/bell-schedules", headers=HEADERS)
                assert bells.status_code == 200, bells.text
                expected_pair = {"number": 1, "starts_at": "08:45", "ends_at": "10:05"}
                assert bells.json() == [{"id": "55", "name": "Сетка 55", "pairs": [expected_pair]}]
                assert bells.headers["X-Data-Stale"] == "false"
                after_bells = len(statements)
                repeated_bells = await client.get("/api/v1/schedule/bell-schedules", headers=HEADERS)
                assert repeated_bells.json() == bells.json() and len(statements) == after_bells + 1
                assert "schedules" in bell_queries[-2]
                assert "failed" in bell_queries[-1] and "schedules" not in bell_queries[-1]
                # Карточка использует тот же реальный снимок Т2 и отдельный ключ Redis.
                for entry_id, expected_status in (("990100", 200), ("missing-id", 404)):
                    entry_key = build_schedule_entry_cache_key(
                        access_scope="lks:snapshot:all:v1", entry_id=entry_id
                    )
                    keys.append(entry_key)
                    detail = await client.get(f"/api/v1/schedule/entries/{entry_id}", headers=HEADERS)
                    assert detail.status_code == expected_status, detail.text
                    if expected_status == 200:
                        assert detail.json()["starts_at"] == "09:00"
                        assert detail.json()["id"] == entry_id
                        assert detail.json()["group"]["id"] == GROUP
                        assert detail.json()["source"]["system"] == "tandem"
                        assert detail.json()["source"]["fetched_at"]
                    after_detail = len(statements)
                    repeated = await client.get(f"/api/v1/schedule/entries/{entry_id}", headers=HEADERS)
                    assert repeated.status_code == expected_status
                    if expected_status == 200:
                        assert repeated.json() == detail.json()
                    else:
                        assert repeated.json()["code"] == detail.json()["code"] == "not_found"
                    assert len(statements) == after_detail
                assert all(command == "SELECT" for command in statements)
                # Оба представления используют одну выборку и не теряют занятия на границах страниц.
                grouped_params = PARAMS | {"view": "by_day", "limit": "1", "sort": "-date,-pair_number"}
                grouped_ids = []
                grouped_cursor = None
                for _ in range(4):
                    page_params = grouped_params | ({"cursor": grouped_cursor} if grouped_cursor else {})
                    keys.append(
                        build_schedule_cache_key(
                            **key_parameters,
                            view="by_day",
                            limit=1,
                            sort="-date,-pair_number",
                            cursor=grouped_cursor,
                        )
                    )
                    grouped = await client.get("/api/v1/schedule", params=page_params, headers=HEADERS)
                    assert grouped.status_code == 200, grouped.text
                    for day in grouped.json()["items"]:
                        assert all(item["date"] == day["date"] for item in day["items"])
                        grouped_ids.extend(item["id"] for item in day["items"])
                    before_conditional = len(statements)
                    unchanged = await client.get(
                        "/api/v1/schedule",
                        params=page_params,
                        headers=HEADERS | {"If-None-Match": grouped.headers["ETag"]},
                    )
                    assert unchanged.status_code == 304 and unchanged.content == b""
                    assert len(statements) == before_conditional
                    grouped_cursor = grouped.json()["meta"]["next_cursor"]
                    if grouped_cursor is None:
                        break
                assert grouped_ids == [item["id"] for item in reversed(first.json()["items"])]
                # Т4.5: тот же прогретый Redis не предоставляет чужую область.
                previous_user = app.dependency_overrides.get(get_current_user)
                app.dependency_overrides[get_current_user] = lambda: User(
                    "student", "student", ("student",), schedule_group_ids=(GROUP,)
                )
                try:
                    own = await client.get("/api/v1/schedule", params=PARAMS, headers=HEADERS)
                    assert own.status_code == 200
                    denied = await client.get(
                        "/api/v1/schedule", params=PARAMS | {"group_id": "990099"}, headers=HEADERS
                    )
                    assert denied.status_code == 403
                    app.dependency_overrides[get_current_user] = lambda: User(
                        "other", "other", ("student",), schedule_group_ids=("990099",)
                    )
                    denied_card = await client.get("/api/v1/schedule/entries/990100", headers=HEADERS)
                    assert denied_card.status_code in {403, 404}
                finally:
                    if previous_user is None:
                        app.dependency_overrides.pop(get_current_user, None)
                    else:
                        app.dependency_overrides[get_current_user] = previous_user

                wrong_sort = await client.get(
                    "/api/v1/schedule",
                    params=PARAMS | {"cursor": cursor, "sort": "-date"},
                    headers=HEADERS,
                )
                assert wrong_sort.status_code == 400
                app.dependency_overrides[get_current_user] = lambda: User(
                    "1", "operator", ("operator", "methodist")
                )
                status = await client.get("/api/v1/schedule/source-status")
                assert status.status_code == 200
                publication = status.json()["last_success_at"]
                assert status.json()["mode"] == "snapshot"
                assert status.json()["is_stale"] is False
                assert "last_attempt_at" not in status.json()
                repeated_status = await client.get("/api/v1/schedule/source-status")
                assert repeated_status.json()["last_success_at"] == publication
                if previous_user is None:
                    app.dependency_overrides.pop(get_current_user, None)
                else:
                    app.dependency_overrides[get_current_user] = previous_user
                bell_url = "/api/v1/schedule/bell-schedules?bell_schedule_id=55"
                await _check_interrupted_publication(cache_bells, client, bell_url, bells.json())
                await sync_bells(source, app.state.db_sessions, cache_bells)
                await _check_bell_rollback(source, cache_bells, client, bell_url, bells.json())
                source.fetch.return_value = [pair]
                await sync_bells(source, app.state.db_sessions, cache_bells)
                # При восстановлении Redis до истечения TTL статус в старом кэше ещё успешный.
                down = AsyncMock()
                down.eval.side_effect = RedisConnectionError()
                lost_cache = BellCache(down)
                lost_cache.invalidate = AsyncMock(side_effect=RedisConnectionError())
                source.fetch.return_value = []
                with pytest.raises(RedisConnectionError):
                    await sync_bells(source, app.state.db_sessions, lost_cache)
                down.eval.assert_awaited_once()
                assert not (await cache_bells.load()).is_stale
                recovered = await client.get(bell_url, headers=HEADERS)
                assert recovered.json() == bells.json() and recovered.headers["X-Data-Stale"] == "true"

                source.fetch.return_value = [pair, pair | {"endtime_p": 606}]
                with pytest.raises(ValueError):
                    await sync_bells(source, app.state.db_sessions, cache_bells)
                stale = await client.get(bell_url, headers=HEADERS)
                assert stale.headers["X-Data-Stale"] == "true" and stale.json() == bells.json()
                await _check_bell_race(source, cache_bells, monkeypatch)
                empty = await client.get(bell_url, headers=HEADERS)
                assert empty.headers["X-Data-Stale"] == "false" and empty.json() == []
                assert (await cache_bells.load(backup=True)).schedules == []
                card = await client.get("/api/v1/schedule/entries/990100", headers=HEADERS)
                assert card.json()["starts_at"] == "09:00" and card.json()["pair_number"] == 1
                if db_schema == "education":
                    # Обновление должно сработать до TTL через настоящий рабочий метод публикации Т2.
                    assert await app.state.redis.ttl(keys[0]) > 0
                    reader = AsyncMock()
                    reader.fetch.return_value = [source_row(990200, START, pair_number=4)]
                    cache = ScheduleCache(app.state.redis)
                    invalidate = cache.invalidate_all
                    async with app.state.schedule_db_sessions() as publishing_session:

                        async def invalidate_after_commit():
                            assert not publishing_session.in_transaction()
                            return await invalidate()

                        cache.invalidate_all = AsyncMock(side_effect=invalidate_after_commit)
                        updated_id = await sync_schedule_snapshot(
                            reader, publishing_session, "group", int(GROUP), START, END, cache=cache
                        )
                        cache.invalidate_all.assert_awaited_once()
                    snapshot_ids.append(UUID(updated_id))
                    scopes.append(f"group:{GROUP}:{START}:{END}")
                    assert all([await app.state.redis.exists(key) == 0 for key in keys])
                    removed = await client.get("/api/v1/schedule/entries/990100", headers=HEADERS)
                    assert removed.status_code == 404 and removed.json()["code"] == "not_found"
                    keys.append(
                        build_schedule_entry_cache_key(access_scope="lks:snapshot:all:v1", entry_id="990200")
                    )
                    new_entry = await client.get("/api/v1/schedule/entries/990200", headers=HEADERS)
                    assert new_entry.status_code == 200 and new_entry.json()["pair_number"] == 4
                    updated = await client.get(
                        "/api/v1/schedule",
                        params=PARAMS,
                        headers=HEADERS | {"If-None-Match": first.headers["ETag"]},
                    )
                    assert updated.status_code == 200
                    assert updated.headers["ETag"] != first.headers["ETag"]
                    latest = updated
                    assert len(updated.json()["items"]) == 1
                    assert updated.json()["items"][0]["pair_number"] == 4
                    assert "_schedule_cache_revision" not in updated.json()
                    old_page = await client.get(
                        "/api/v1/schedule", params=PARAMS | {"limit": "1", "cursor": cursor}, headers=HEADERS
                    )
                    assert old_page.status_code == 409
                await app.state.redis.delete(keys[0])
                before = len(statements)
                revalidated = await client.get(
                    "/api/v1/schedule",
                    params=PARAMS,
                    headers=HEADERS | {"If-None-Match": latest.headers["ETag"]},
                )
                assert revalidated.status_code == 304
                assert revalidated.content == b""
                assert revalidated.headers["ETag"] == latest.headers["ETag"]
                assert len(statements) > before
                reread = await client.get("/api/v1/schedule", params=PARAMS, headers=HEADERS)
                assert reread.status_code == 200
                assert reread.headers["ETag"] == latest.headers["ETag"]
                assert (
                    reread.json()["items"][0]["source"]["fetched_at"]
                    != latest.json()["items"][0]["source"]["fetched_at"]
                )
                # Нет опубликованного снимка — используем резервную выборку Redis.
                async with app.state.schedule_db_sessions() as session, session.begin():
                    await session.execute(
                        delete(ActiveScheduleSnapshot).where(ActiveScheduleSnapshot.scope.in_(scopes))
                    )
                await app.state.redis.delete(keys[0])
                missing = await client.get("/api/v1/schedule", params=PARAMS, headers=HEADERS)
                assert missing.status_code == 200
                assert missing.headers["X-Data-Stale"] == "true"
                assert missing.json() == reread.json()
                await app.state.redis.delete(f"snapshot:{keys[0]}")
                missing = await client.get("/api/v1/schedule", params=PARAMS, headers=HEADERS)
                assert missing.status_code == 503
                assert missing.json()["code"] == "schedule_source_unavailable"
                assert await app.state.redis.exists(keys[0]) == 0
        finally:
            event.remove(app.state.db.sync_engine, "before_cursor_execute", record_sql)
            await app.state.redis.delete(cache_bells.key, cache_bells.backup, cache_bells.revision)
            async with app.state.db_sessions() as session, session.begin():
                await session.execute(delete(BellCatalog))
            for key in keys:
                await app.state.redis.delete(key)
            async with app.state.schedule_db_sessions() as session, session.begin():
                await session.execute(
                    delete(ActiveScheduleSnapshot).where(ActiveScheduleSnapshot.scope.in_(scopes))
                )
                if snapshot_ids:
                    await session.execute(
                        delete(ScheduleSnapshot).where(ScheduleSnapshot.id.in_(snapshot_ids))
                    )
                for model, source_id in (
                    (ScheduleGroup, GROUP),
                    (ScheduleTeacher, "990020"),
                    (ScheduleRoom, "990030"),
                    (ScheduleDiscipline, "990040"),
                ):
                    await session.execute(delete(model).where(model.source_id == source_id))
