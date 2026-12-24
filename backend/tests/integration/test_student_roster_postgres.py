"""Сквозная проверка состава групп на двух изолированных базах PostgreSQL."""

import asyncio
from collections import deque
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import asyncpg
import pytest
from pydantic import SecretStr
from sqlalchemy import func, select, text
from test_course_policy_postgres import BASE, _identity
from test_course_policy_postgres import course as course
from test_courses_postgres import _test_url
from test_courses_postgres import sessions as sessions
from test_courses_postgres import target as target

from app.core.config import settings
from app.main import app, lifespan
from app.models.courses import FosVersion, RpdVersion
from app.models.gradebook import GradebookJournalPlan
from app.models.grading_rules import GradingStudentSource
from app.models.journal import JournalStudent, StudentRosterLink
from app.models.tandem_outbox import TandemOutbox
from app.services.student_roster import sync_student_roster
from app.source.tandem.client import TandemClient, TandemReadSnapshot
from app.source.tandem.student_roster import InvalidRoster
from scripts.upgrade_local_courses import upgrade_local

pytestmark = pytest.mark.integration
_STUDENT = UUID(int=70001)
_OTHER = UUID(int=70002)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS roles(id bigint, guid_p text);
CREATE OR REPLACE VIEW personrole_t AS SELECT * FROM roles
WHERE current_setting('transaction_read_only') = 'on'
  AND current_setting('transaction_isolation') = 'repeatable read';
CREATE TABLE IF NOT EXISTS student_t(id bigint, group_id bigint, status_id bigint, archival_p boolean);
CREATE TABLE IF NOT EXISTS group_t(id bigint, archival_p boolean);
CREATE TABLE IF NOT EXISTS studentstatus_t(id bigint, shorttitle_p text, active_p boolean);
CREATE TABLE IF NOT EXISTS com_abs_history_element_t(
    id bigint, owner_id bigint, datefrom_p timestamp, dateto_p timestamp);
CREATE TABLE IF NOT EXISTS stud_prop_history_element_t(
    id bigint, grouplink_id bigint, statuslink_id bigint, lastname_p text, firstname_p text,
    middlename_p text);
CREATE TABLE IF NOT EXISTS abstractstudentextract_t(id bigint, entity_id bigint, committed_p boolean);
CREATE TABLE IF NOT EXISTS excludestuextract_t(id bigint, date_p date);
CREATE TABLE IF NOT EXISTS excludestulistextract_t(id bigint, excludedate_p date);
CREATE TABLE IF NOT EXISTS restorationstuextract_t(id bigint, restorationdate_p date);
TRUNCATE roles,student_t,group_t,studentstatus_t,com_abs_history_element_t,stud_prop_history_element_t,
         abstractstudentextract_t,excludestuextract_t,excludestulistextract_t,restorationstuextract_t;
INSERT INTO studentstatus_t VALUES (1,'а',true),(2,'отч',false),(3,'аоб',false);
INSERT INTO group_t VALUES (11,false),(12,false);
INSERT INTO student_t VALUES (1,11,1,false),(2,12,1,false);
INSERT INTO com_abs_history_element_t VALUES (1,1,current_date-2,null),(2,2,current_date-2,null);
INSERT INTO stud_prop_history_element_t VALUES (1,11,1,'Тест','Первый',null),(2,12,1,'Тест','Второй','Б');
"""


@pytest.fixture
async def source(target, monkeypatch):
    """Подготовить отдельную синтетическую базу с проверкой режима чтения."""
    url = _test_url("LKS_ROSTER_SOURCE_TEST_DSN")
    assert url.database != target.database and url.database.endswith("roster_source_test")
    monkeypatch.setattr(settings, "tandem_db_dsn", SecretStr(url.render_as_string(hide_password=False)))
    monkeypatch.setattr(settings, "lks_db_dsn", SecretStr(target.render_as_string(hide_password=False)))
    monkeypatch.setattr("app.source.tandem.client._requests", deque())
    conn = await asyncpg.connect(url.set(drivername="postgresql").render_as_string(hide_password=False))
    reader = TandemClient()
    try:
        async with conn.transaction():
            await conn.execute(_SCHEMA)
            await conn.executemany("INSERT INTO roles VALUES ($1,$2)", [(1, _STUDENT.hex), (2, str(_OTHER))])
        yield conn, reader
    finally:
        await reader.close()
        await conn.close()


async def _group(sessions, student=_STUDENT):
    async with sessions() as session:
        return await session.scalar(select(JournalStudent.group_id).where(JournalStudent.id == student))


async def _sync(sessions, reader):
    async with sessions.begin() as session:
        return await sync_student_roster(session, reader)


async def test_transfer_and_history(sessions, source, course, client):
    """Проверить перевод, отзыв прав, сохранение истории и подавление обратной очереди."""
    conn, reader = source
    _, _, group, offering, _ = course
    headers = _identity(_STUDENT, ("student",), [group], [offering])
    await conn.execute("UPDATE group_t SET id=$1 WHERE id=11", int(group))
    await conn.execute("UPDATE student_t SET group_id=$1 WHERE id=1", int(group))
    await conn.execute("UPDATE stud_prop_history_element_t SET grouplink_id=$1 WHERE id=1", int(group))
    unrelated = uuid4()
    events = (
        select(func.count()).select_from(TandemOutbox).where(TandemOutbox.source_table == "journal_student")
    )
    async with sessions.begin() as session:
        before = await session.scalar(events)
        assert await sync_student_roster(session, reader) == 2
        assert await sync_student_roster(session, reader) == 2
        assert await session.scalar(events) == before
        assert (await session.get(JournalStudent, _STUDENT)).name == "Тест Первый"
        session.add(JournalStudent(id=unrelated, name="Локальный", group_id=group))
        session.add(
            GradingStudentSource(
                offering_id=offering,
                student_id=_STUDENT,
                source_student_guid=_STUDENT,
                source_journal_guid=uuid4(),
                source_group_id=group,
                source_wpe_id="1",
                source_wpe_guid=uuid4(),
            )
        )
        await session.merge(
            GradebookJournalPlan(student_id=_STUDENT, source_plan_id="1", observed_at=datetime.now(UTC))
        )
    assert [row["offering_id"] for row in (await client.get(BASE, headers=headers)).json()] == [str(offering)]
    await conn.execute("""
        UPDATE com_abs_history_element_t SET dateto_p=current_date WHERE id=1;
        INSERT INTO com_abs_history_element_t VALUES(3,1,current_date,null);
        INSERT INTO stud_prop_history_element_t VALUES(3,12,1,'Тест','Новый','А');
        UPDATE student_t SET group_id=12 WHERE id=1;
        DELETE FROM student_t WHERE id=2;
    """)
    async with sessions() as session:
        assert await sync_student_roster(session, reader) == 1
        await session.rollback()
    assert await _group(sessions) == group
    assert await _sync(sessions, reader) == 1
    assert await _group(sessions) == "12"
    assert await _group(sessions, _OTHER) is None
    assert await _group(sessions, unrelated) == group
    assert (await client.get(BASE, headers=headers)).json() == []
    async with sessions() as session:
        assert await session.scalar(events) == before + 1
        assert (await session.get(JournalStudent, _STUDENT)).name == "Тест Новый А"
        assert (await session.get(GradingStudentSource, (offering, _STUDENT))).source_group_id == group
        assert await session.get(GradebookJournalPlan, _STUDENT)
        assert await session.get(StudentRosterLink, _OTHER)


async def test_first_import_of_excluded_student(sessions, source, course, client):
    """Снять устаревшую группу при первом импорте и восстановить её на прежнем UUID."""
    conn, reader = source
    _, _, group, offering, _ = course
    student, unknown, unrelated = uuid4(), uuid4(), uuid4()
    first = uuid4().int % 10**15 + 1000
    headers = _identity(student, ("student",), [group], [offering])
    events = (
        select(func.count()).select_from(TandemOutbox).where(TandemOutbox.source_table == "journal_student")
    )
    async with sessions.begin() as session:
        session.add(JournalStudent(id=student, group_id=group, name="Прежнее имя"))
        session.add(JournalStudent(id=unrelated, group_id=group, name="Локальный"))
        await session.flush()
        session.add(
            GradebookJournalPlan(student_id=student, source_plan_id="2", observed_at=datetime.now(UTC))
        )
        before = await session.scalar(events)
    assert [row["offering_id"] for row in (await client.get(BASE, headers=headers)).json()] == [str(offering)]
    await conn.execute("INSERT INTO group_t VALUES ($1,false)", int(group))
    for key, actor in [(first, student), (first + 1, unknown)]:
        await conn.execute("INSERT INTO roles VALUES ($1,$2)", key, actor.hex)
        await conn.execute("INSERT INTO student_t VALUES ($1,$2,1,false)", key, int(group))
        await conn.execute("INSERT INTO com_abs_history_element_t VALUES ($1,$1,current_date-5,null)", key)
        await conn.execute(
            "INSERT INTO stud_prop_history_element_t VALUES ($1,$2,1,'Тест','Новый',null)", key, int(group)
        )
        await conn.execute("INSERT INTO abstractstudentextract_t VALUES ($1,$1,true)", key)
        await conn.execute("INSERT INTO excludestuextract_t VALUES ($1,current_date-1)", key)
    for _ in range(2):
        assert await _sync(sessions, reader) == 2
        assert (await client.get(BASE, headers=headers)).json() == []
        async with sessions() as session:
            old = await session.get(JournalStudent, student)
            assert old.name == "Прежнее имя" and old.group_id is None
            assert (await session.get(StudentRosterLink, student)).source_id == first
            assert await session.get(GradebookJournalPlan, student)
            assert await session.get(JournalStudent, unknown) is None
            assert await session.get(StudentRosterLink, unknown) is None
            assert (await session.get(JournalStudent, unrelated)).group_id == group
            assert await session.scalar(events) == before
    await conn.execute("INSERT INTO abstractstudentextract_t VALUES ($1,$2,true)", first + 2, first)
    await conn.execute("INSERT INTO restorationstuextract_t VALUES ($1,current_date)", first + 2)
    assert await _sync(sessions, reader) == 3
    assert await _group(sessions, student) == group
    assert [row["offering_id"] for row in (await client.get(BASE, headers=headers)).json()] == [str(offering)]
    async with sessions() as session:
        assert await session.get(GradebookJournalPlan, student)
        assert await session.scalar(events) == before


async def test_status_and_orders(sessions, source):
    """Проверить дату приказов, восстановление, архив и прекращение членства."""
    conn, reader = source
    await conn.execute("""
        INSERT INTO abstractstudentextract_t VALUES (1,1,true),(2,2,false),(3,1,true),(4,2,true);
        INSERT INTO excludestuextract_t VALUES(1,current_date-2),(4,current_date+1);
        INSERT INTO excludestulistextract_t VALUES(2,current_date);
        INSERT INTO restorationstuextract_t VALUES(3,current_date+1);
    """)
    assert await _sync(sessions, reader) == 1
    assert await _group(sessions) is None
    await conn.execute("""
        UPDATE restorationstuextract_t SET restorationdate_p=current_date;
        UPDATE abstractstudentextract_t SET committed_p=true WHERE id=2;
    """)
    assert await _sync(sessions, reader) == 1
    assert await _group(sessions) == "11"
    assert await _group(sessions, _OTHER) is None
    for change in (
        "UPDATE group_t SET archival_p=true WHERE id=11",
        "UPDATE group_t SET archival_p=false; UPDATE student_t SET archival_p=true WHERE id=1",
        "UPDATE student_t SET archival_p=false, status_id=2 WHERE id=1; "
        "UPDATE stud_prop_history_element_t SET statuslink_id=2 WHERE id=1",
    ):
        await conn.execute(change)
        assert await _sync(sessions, reader) == 0
        assert await _group(sessions) is None


@pytest.mark.parametrize(
    "damage",
    [
        "DELETE FROM student_t",
        "DELETE FROM roles WHERE id=1",
        "UPDATE roles SET guid_p='invalid' WHERE id=1",
        "UPDATE roles SET guid_p=(SELECT guid_p FROM roles WHERE id=1) WHERE id=2",
        "UPDATE roles SET guid_p='00000000000000000000000000000333' WHERE id=1",
        "UPDATE roles SET guid_p=CASE id WHEN 1 THEN '00000000000000000000000000000333' "
        "ELSE '00000000000000000000000000000334' END",
        "DELETE FROM group_t WHERE id=11",
        "DELETE FROM stud_prop_history_element_t WHERE id=1",
        "UPDATE student_t SET group_id=12 WHERE id=1",
        "UPDATE stud_prop_history_element_t SET statuslink_id=2 WHERE id=1",
        "INSERT INTO com_abs_history_element_t SELECT * FROM com_abs_history_element_t WHERE id=1",
    ],
)
async def test_invalid_snapshot(sessions, source, damage):
    """Отклонить неоднозначную или неполную выборку без частичного применения."""
    conn, reader = source
    assert await _sync(sessions, reader) == 2
    await conn.execute("UPDATE student_t SET archival_p=true WHERE id=2")
    await conn.execute(damage)
    with pytest.raises(InvalidRoster):
        await _sync(sessions, reader)
    assert await _group(sessions) == "11"
    assert await _group(sessions, _OTHER) == "12"


async def test_truncated_result(sessions, source, monkeypatch):
    """Отклонить обрыв выдачи при корректном числе ролей в базе."""
    _, reader = source
    assert await _sync(sessions, reader) == 2
    original = TandemReadSnapshot.fetch

    async def _cut(snapshot, query, *args):
        return (await original(snapshot, query, *args))[:1]

    monkeypatch.setattr(TandemReadSnapshot, "fetch", _cut)
    with pytest.raises(InvalidRoster):
        await _sync(sessions, reader)
    assert await _group(sessions) == "11"
    assert await _group(sessions, _OTHER) == "12"


async def test_schema_before_source(sessions):
    """Отказаться от чтения до установки миграции состава групп."""
    from sqlalchemy.exc import ProgrammingError

    reader = AsyncMock()
    async with sessions() as session:
        await session.execute(text("ALTER TABLE app.student_roster_link RENAME TO pending_link"))
        with pytest.raises(ProgrammingError):
            await sync_student_roster(session, reader)
        reader.connect.assert_not_awaited()
        await session.rollback()


async def test_leave(sessions, source):
    """Сохранить группу при переходе в академический отпуск до прекращения членства."""
    conn, reader = source
    assert await _sync(sessions, reader) == 2
    await conn.execute("""
        UPDATE student_t SET status_id=3 WHERE id=1;
        UPDATE stud_prop_history_element_t SET statuslink_id=3 WHERE id=1;
    """)
    assert await _sync(sessions, reader) == 2
    assert await _group(sessions) == "11"
    await conn.execute("""
        INSERT INTO abstractstudentextract_t VALUES (1,1,true);
        INSERT INTO excludestuextract_t VALUES(1,current_date);
    """)
    assert await _sync(sessions, reader) == 1
    assert await _group(sessions) is None


async def test_concurrent_and_bounded(sessions, source, monkeypatch):
    """Исключить второй запуск до чтения и отказать при превышении лимита."""
    _, reader = source
    async with sessions.begin() as session:
        assert await sync_student_roster(session, reader) == 2
        other = AsyncMock()
        assert await _sync(sessions, other) is None
        other.connect.assert_not_awaited()
    monkeypatch.setattr(settings, "student_roster_max_records", 1)
    with pytest.raises(InvalidRoster):
        await _sync(sessions, reader)


async def test_lifespan_sync(sessions, source, monkeypatch):
    """Проверить запуск, повтор после сбоя, остановку и отключение обновлений."""
    conn, _ = source
    monkeypatch.setattr("app.main.monitor_outboxes", AsyncMock())
    monkeypatch.setattr(settings, "student_roster_sync_interval_seconds", 1)
    monkeypatch.setattr(settings, "student_roster_sync_enabled", True)
    monkeypatch.setattr(settings, "courses_s3_bucket", "")
    monkeypatch.setattr(settings, "statement_s3_bucket", "")
    async with sessions.begin() as session:
        student = await session.get(JournalStudent, _STUDENT)
        if student:
            student.group_id = None
    results = asyncio.Queue()
    logger = Mock()
    logger.info.side_effect = logger.warning.side_effect = lambda event, **kwargs: results.put_nowait(event)
    monkeypatch.setattr("app.services.student_roster.logger", logger)
    async with lifespan(app):
        assert await asyncio.wait_for(results.get(), 5) == "student_roster_synced"
        assert await _group(sessions) == "11"
        await conn.execute("UPDATE student_t SET group_id=12 WHERE id=1")
        assert await asyncio.wait_for(results.get(), 5) == "student_roster_sync_failed"
        assert await _group(sessions) == "11"
        await conn.execute("UPDATE stud_prop_history_element_t SET grouplink_id=12 WHERE id=1")
        assert await asyncio.wait_for(results.get(), 5) == "student_roster_synced"
        assert await _group(sessions) == "12"
    monkeypatch.setattr(settings, "student_roster_sync_enabled", False)
    await conn.execute("UPDATE student_t SET archival_p=true")
    async with lifespan(app):
        await asyncio.sleep(1.1)
        assert results.empty()
        assert await _group(sessions) == "12"


async def test_local_migration_guard(sessions):
    """Отказать при совпадении номера с каталогом звонков и сохранить исходную схему."""
    async with sessions() as session:
        await session.execute(text("UPDATE public.alembic_version SET version_num='20261224_01'"))
        assert await session.scalar(text("SELECT to_regclass('education.bell_catalog') IS NOT NULL"))
        connection = await session.connection()
        with pytest.raises(ValueError):
            await connection.run_sync(upgrade_local)
        assert await session.scalar(text("SELECT version_num FROM public.alembic_version")) == "20261224_01"
        await session.rollback()


@pytest.mark.parametrize(
    "damage",
    [
        "ALTER TABLE app.fos_version DROP CONSTRAINT uq_fos_version",
        "ALTER TABLE app.rpd_version DROP CONSTRAINT ck_rpd_version; "
        "ALTER TABLE app.rpd_version ALTER COLUMN version TYPE text",
        "ALTER TABLE app.rpd_version DROP CONSTRAINT ck_rpd_version",
        "ALTER TABLE app.rpd_version DROP CONSTRAINT rpd_version_pkey",
        "ALTER TABLE app.fos_version DROP CONSTRAINT fos_version_offering_id_fkey",
        "ALTER TABLE app.fos_version ALTER COLUMN sha256 TYPE varchar(70)",
        "ALTER TABLE app.fos_version ALTER COLUMN created_at TYPE timestamp",
        "ALTER TABLE app.fos_version ALTER COLUMN created_at DROP DEFAULT",
        "ALTER TABLE app.discipline_offering ALTER COLUMN title DROP NOT NULL",
        "ALTER TABLE app.discipline_offering RENAME TO old_offering; "
        "CREATE VIEW app.discipline_offering AS SELECT * FROM app.old_offering",
        "",
    ],
)
async def test_local_migration_shape(sessions, course, damage):
    """Проверить сохранность обеих историй при переходе и отказ при изменении исходной схемы."""
    actor, _, _, offering, _ = course
    async with sessions() as session:
        await session.execute(text("UPDATE public.alembic_version SET version_num='20261224_01'"))
        await session.execute(text("ALTER TABLE app.discipline_offering DROP COLUMN binding_revision"))
        await session.execute(text("DROP TABLE app.student_roster_link"))
        await session.execute(text("DROP TABLE education.bell_catalog"))
        for model in (RpdVersion, FosVersion):
            session.add(model(offering_id=offering, version=1, size=256, sha256="a" * 64, created_by=actor))
        await session.flush()
        connection = await session.connection()
        for ddl in damage.split(";"):
            if ddl:
                await session.execute(text(ddl))
        if damage:
            with pytest.raises(ValueError):
                await connection.run_sync(upgrade_local)
        else:
            await connection.run_sync(upgrade_local)
        assert await session.scalar(text("SELECT version_num FROM public.alembic_version")) == (
            "20261224_01" if damage else "20261224_courses_roster"
        )
        assert await session.scalar(text("SELECT to_regclass('app.student_roster_link') IS NOT NULL")) == (
            not damage
        )
        assert await session.scalar(text("SELECT to_regclass('education.bell_catalog') IS NOT NULL")) == (
            not damage
        )
        for model in (RpdVersion, FosVersion):
            assert await session.scalar(select(model.sha256).where(model.offering_id == offering)) == "a" * 64
        await session.rollback()


@pytest.mark.parametrize("damaged", [False, True])
async def test_local_migration_with_links(sessions, damaged):
    """Проверить переход со старой схемы групп без удаления записей и смены их ключей."""
    async with sessions() as session:
        await session.execute(text("UPDATE public.alembic_version SET version_num='20261224_courses_roster'"))
        await session.execute(text("ALTER TABLE app.discipline_offering DROP COLUMN binding_revision"))
        await session.execute(text("DROP TABLE education.bell_catalog"))
        student = uuid4()
        session.add(JournalStudent(id=student, name="Студент", group_id="42"))
        await session.flush()
        session.add(StudentRosterLink(student_id=student, source_id=uuid4().int % 10**15 + 1000))
        await session.flush()
        connection = await session.connection()
        if damaged:
            await session.execute(
                text("ALTER TABLE app.student_roster_link DROP CONSTRAINT student_roster_link_source_id_key")
            )
            with pytest.raises(ValueError):
                await connection.run_sync(upgrade_local)
        else:
            await connection.run_sync(upgrade_local)
        assert await session.scalar(text("SELECT to_regclass('education.bell_catalog') IS NOT NULL")) == (
            not damaged
        )
        assert await session.get(StudentRosterLink, student)
        await session.rollback()
