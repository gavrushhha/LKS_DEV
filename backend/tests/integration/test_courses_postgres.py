"""Сквозные проверки закреплений, истории PDF и сохранности ключей на PostgreSQL."""

import asyncio
import os
import subprocess
import sys
from datetime import UTC, date, datetime
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import asyncpg
import pytest
from pydantic import SecretStr
from sqlalchemy import delete, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.access_deps import get_access_client
from app.core.config import settings
from app.core.course_deps import get_course_policy
from app.core.curriculum_access import require_teacher_progress, require_teacher_write
from app.core.deps import User, get_current_user
from app.core.errors import ApiError
from app.integrations.access import AccessClient
from app.integrations.course_files import CourseFiles
from app.main import app
from app.models.courses import DisciplineOffering, FosVersion, RpdVersion
from app.models.curriculum import PlanItem, TrajectoryAssignment
from app.models.grading_rules import GradingAttendanceBasis
from app.models.journal import AuditRecord, JournalStudent, Lesson, Offering
from app.models.schedule_dictionary import ScheduleDiscipline, ScheduleGroup
from app.models.sick_leave import (
    SickLeave,
    SickLeaveLesson,
    SickLeaveNotification,
    SickLeaveNotificationBatch,
)
from app.models.tandem_outbox import TandemOutbox
from app.schemas.curriculum import CurriculumItemSnapshot, CurriculumSnapshot
from app.services.course_sync import sync_courses
from app.services.curriculum_import import import_confirmed_plan
from app.services.sick_leave_notifications import prepare_one
from app.services.sick_leave_staff import SickLeaveStaffService
from app.source.tandem.courses import Assignment
from scripts.sync_courses import sync

pytestmark = pytest.mark.integration
BACKEND = Path(__file__).resolve().parents[2]


def _test_url(key):
    value = os.getenv(key)
    if not value:
        if os.getenv("LKS_RUN_INTEGRATION") == "1":
            pytest.fail(f"Обязательной проверке нужна отдельная PostgreSQL в {key}")
        pytest.skip(f"Нужна отдельная PostgreSQL в {key}")
    url = make_url(value)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        raise ValueError("Допустима только отдельная PostgreSQL *_test")
    return url


@pytest.fixture(scope="module")
def target():
    """Применить штатные миграции к тестовой базе."""
    url = _test_url("LKS_COURSES_TEST_DSN")
    subprocess.run(  # noqa: S603
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=BACKEND,
        env=os.environ | {"APP_ENV": "dev", "LKS_DB_DSN": url.render_as_string(hide_password=False)},
        check=True,
    )
    return url


@pytest.fixture
async def sessions(target):
    """Подключить локальный PostgreSQL для сервисов и HTTP."""
    engine = create_async_engine(target)
    try:
        app.state.db_sessions = async_sessionmaker(engine, expire_on_commit=False)
        yield app.state.db_sessions
    finally:
        await engine.dispose()


def _group():
    return str(uuid4().int % 10**15 + 1)


async def _offering(sessions, teacher, period, group, unit):
    async with sessions.begin() as session:
        offering = Offering(teacher_id=teacher, period_id=period, group_id=group, curriculum_unit_id=unit)
        session.add(ScheduleGroup(source_id=group))
        await session.flush()
        session.add(offering)
        await session.flush()
        return offering.id


class SyntheticBucket:
    """Синтетический клиент S3 с проверкой условной записи и изоляции ключей."""

    def __init__(self):
        """Подготовить пустую корзину."""
        self.objects = {}
        self.error = False

    def put_object(self, **params):
        """Сохранить объект или воспроизвести отказ S3."""
        assert params["Bucket"] == "closed" and params["IfNoneMatch"] == "*"
        assert params["ContentType"] == "application/pdf"
        if self.error:
            raise OSError
        assert params["Key"] not in self.objects
        self.objects[params["Key"]] = params["Body"]

    def get_object(self, **params):
        """Прочитать сохранённый объект."""
        data = self.objects[params["Key"]]
        return {"Body": BytesIO(data), "ContentLength": len(data), "ContentType": "application/pdf"}


async def test_pdf_lifecycle(sessions, client, synthetic_pdf, monkeypatch):
    """Проверить две независимые последовательности, отказы и актуальную проверку прав."""
    teacher, period = uuid4(), uuid4()
    allowed = await _offering(sessions, teacher, period, _group(), uuid4())
    foreign = await _offering(sessions, uuid4(), period, _group(), uuid4())
    async with sessions.begin() as session:
        session.add(
            DisciplineOffering(
                offering_id=allowed,
                registry_id=(await session.get(Offering, allowed)).curriculum_unit_id,
                part_id=uuid4(),
                title="Курс",
                active=True,
            )
        )
    actor = User(str(teacher), "synthetic", ("teacher",))
    policy = AsyncMock()
    policy.scope.return_value = frozenset({allowed})
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: actor)
    monkeypatch.setitem(app.dependency_overrides, get_course_policy, lambda: policy)
    bucket = SyntheticBucket()
    app.state.course_files = CourseFiles(bucket, "closed")
    base = "/api/v1/courses"
    for route in (base, f"{base}/{allowed}/rpd/versions", f"{base}/{allowed}/fos/versions"):
        invalid = await client.get(route, params={"offset": 2**63})
        assert invalid.status_code == 400 and invalid.json()["code"] == "validation_error"
    invalid = await client.get(base + "?group_id=a%00b")
    assert invalid.status_code == 400 and invalid.json()["code"] == "validation_error"
    result = await client.get(base)
    assert result.status_code == 200
    assert [c["offering_id"] for c in result.json()] == [str(allowed)]
    assert (await client.get(base, params={"period_id": str(uuid4())})).json() == []
    assert (await client.get(base, params={"teacher_id": str(uuid4())})).json() == []
    for kind in ("rpd", "fos"):
        path = f"{base}/{foreign}/{kind}"
        for method, route in (("GET", path), ("POST", path), ("GET", path + "/versions")):
            response = await client.request(method, route)
            assert response.status_code == 403
            assert response.json()["code"] == "insufficient_scope"
    assert not bucket.objects
    rpd, fos = (f"{base}/{allowed}/{doc}" for doc in ("rpd", "fos"))
    headers = {"Content-Type": "application/pdf"}
    assert (await client.get(rpd)).status_code == 404
    assert (await client.post(rpd, content=b"data")).status_code == 415
    assert (await client.post(rpd, headers=headers, content=b"bad")).status_code == 422
    with monkeypatch.context() as scoped:
        scoped.setattr(settings, "courses_max_file_bytes", 3)
        assert (await client.post(rpd, headers=headers, content=synthetic_pdf)).status_code == 413
    assert not bucket.objects

    async def upload(path, data):
        response = await client.post(path, content=data, headers=headers)
        assert response.status_code == 201
        return response.json()

    first = await upload(rpd, synthetic_pdf)
    assert first["version"] == 1
    assert (await upload(fos, synthetic_pdf))["version"] == 1
    assert (await client.get(fos)).content == synthetic_pdf
    versions = await asyncio.gather(upload(rpd, synthetic_pdf + b"\n"), upload(rpd, synthetic_pdf + b"\n\n"))
    assert sorted(item["version"] for item in versions) == [2, 3]
    history = (await client.get(rpd + "/versions")).json()
    assert [item["version"] for item in history] == [3, 2, 1]
    assert "created_by" not in first
    assert (await client.get(rpd + "?version=1")).content == synthetic_pdf
    assert (await client.get(fos + "?version=2")).status_code == 404
    bucket.error = True
    assert (await client.post(rpd, content=synthetic_pdf, headers=headers)).status_code == 503
    latest = await client.get(rpd)
    current_key = f"courses/rpd/{history[0]['id']}.pdf"
    assert latest.content == bucket.objects[current_key] != synthetic_pdf
    assert latest.headers["cache-control"] == "private, no-store"
    assert (await client.get(rpd + "/versions")).json() == history
    policy.scope.side_effect = [frozenset({allowed}), frozenset()]
    assert (await client.get(rpd)).status_code == 403
    assert all(c.kwargs["fresh"] for c in policy.scope.await_args_list[-2:])
    policy.scope.side_effect = None
    bucket.objects[current_key] = b"x" * len(latest.content)
    assert (await client.get(rpd)).status_code == 503
    for model in (FosVersion, RpdVersion):
        with pytest.raises(IntegrityError) as failure:
            async with sessions.begin() as session:
                session.add(
                    model(offering_id=uuid4(), size=1, sha256="a" * 64, created_by=teacher, version=1)
                )
        assert failure.value.orig.sqlstate == "23503"


@pytest.mark.parametrize("use_part", [True, False])
async def test_existing_journal_and_curriculum(sessions, use_part):
    """Сохранить журнал, ДЗ и ИУП для исторической привязки по GUID части."""
    teacher, period, registry, part, student = (uuid4() for _ in range(5))
    group, discipline = _group(), _group()
    unit = part if use_part else registry
    old = await _offering(sessions, teacher, period, group, unit)
    source = AsyncMock()
    row = Assignment(plan_id=1, group_id=int(group), registry_id=registry, part_id=part, title="Курс")
    source.read.return_value = [row]
    async with sessions.begin() as session:
        session.add_all(
            [
                Lesson(
                    offering_id=old,
                    homework="Задача",
                    date=date(2026, 9, 1),
                    pair_number=1,
                    lesson_type="lecture",
                ),
                ScheduleDiscipline(source_id=discipline, source_guid=str(registry)),
                JournalStudent(id=student, name="Тест", group_id=group),
            ]
        )
        await session.flush()
        assert await sync_courses(session, source, teacher, period) == 1
        assert await sync_courses(session, source, teacher, period) == 1
        assert (await session.get(Offering, old)).curriculum_unit_id == unit
        assert await session.scalar(select(Lesson.homework).where(Lesson.offering_id == old)) == "Задача"
        assert (await session.get(DisciplineOffering, old)).registry_id == registry
        snapshot = CurriculumSnapshot(
            student_id=student,
            program_id=uuid4(),
            year=2026,
            source_plan_id="test",
            source_revision="1",
            max_hours=1,
            max_credits=1,
            items=[
                CurriculumItemSnapshot(
                    source_item_id="1",
                    discipline_id=discipline,
                    title="Курс",
                    hours=1,
                    credits=1,
                    offering_id=old,
                )
            ],
        )
        plan = await import_confirmed_plan(session, snapshot)
        item = await session.scalar(select(PlanItem.id).where(PlanItem.plan_id == plan))
        actor = User(str(teacher), "synthetic", ("teacher",))
        access = AsyncMock()
        access.has_access.return_value = True
        trajectory = TrajectoryAssignment(
            plan_id=plan,
            plan_item_id=item,
            student_id=student,
            teacher_id=teacher,
            kind="test",
            payload={},
            created_at=datetime.now(UTC),
        )
        session.add(trajectory)
        await session.flush()
        assert (await require_teacher_progress(session, access, actor, trajectory.id))[0] is trajectory
        assert await require_teacher_write(session, access, actor, plan, item) == teacher
        with pytest.raises(ApiError) as denied:
            await require_teacher_write(
                session, access, User(str(uuid4()), "other", ("teacher",)), plan, item
            )
        assert denied.value.status_code == 403
        (await session.get(ScheduleDiscipline, discipline)).source_guid = str(uuid4())
        await session.flush()
        with pytest.raises(ApiError) as mismatch:
            await require_teacher_write(session, access, actor, plan, item)
        assert mismatch.value.status_code == 403
        (await session.get(ScheduleDiscipline, discipline)).source_guid = str(registry)
        source.read.return_value = []
        await sync_courses(session, source, teacher, period)
        assert not (await session.get(DisciplineOffering, old)).active
        assert (await session.get(PlanItem, item)).offering_id == old
        with pytest.raises(ApiError) as withdrawn:
            await require_teacher_write(session, access, actor, plan, item)
        assert withdrawn.value.status_code == 403
        with pytest.raises(ApiError) as revoked:
            await require_teacher_progress(session, access, actor, trajectory.id)
        assert revoked.value.status_code == 403
        source.read.return_value = [row]
        assert await sync_courses(session, source, teacher, period) == 1
        assert await require_teacher_write(session, access, actor, plan, item) == teacher
        session.add(
            Offering(teacher_id=teacher, period_id=period, group_id=group, curriculum_unit_id=registry)
        )
    source.read.return_value = [row]
    with pytest.raises(ApiError) as conflict:
        async with sessions.begin() as session:
            await sync_courses(session, source, teacher, period)
    assert conflict.value.code == "course_mapping_conflict"


_SOURCE_SCHEMA = """
CREATE TABLE IF NOT EXISTS course_roles(id bigint, guid_p text);
CREATE OR REPLACE VIEW personrole_t AS SELECT * FROM course_roles
WHERE current_setting('transaction_read_only') = 'on';
CREATE TABLE IF NOT EXISTS pps_entry_base_t(id bigint);
CREATE TABLE IF NOT EXISTS epp_year_part_t(year_id bigint, part_id bigint, guid_p text);
CREATE TABLE IF NOT EXISTS epl_ind_plan_t(id bigint, pps_id bigint, eppyear_id bigint, archival_p boolean);
CREATE TABLE IF NOT EXISTS epl_time_item_edu_load_t(
    indplan_id bigint, eplindplan2plannedppsrel_id bigint, eplplannedppstimeitem_id bigint,
    eppregistryelementpart_id bigint, yearpart_id bigint
);
CREATE TABLE IF NOT EXISTS epl_ind_plan_2_planned_pps_t(id bigint, indplan_id bigint, plannedpps_id bigint);
CREATE TABLE IF NOT EXISTS epl_pl_pps_t(id bigint, ppsentry_id bigint);
CREATE TABLE IF NOT EXISTS epl_pl_pps_time_item_t(id bigint, pps_id bigint, timeitem_id bigint);
CREATE TABLE IF NOT EXISTS epl_edu_group_time_item_t(
    id bigint, registryelementpart_id bigint, edugroup_id bigint
);
CREATE TABLE IF NOT EXISTS epl_edu_group_t(
    id bigint, yearpart_id bigint, registryelementpart_id bigint, realgroup_id bigint
);
CREATE TABLE IF NOT EXISTS epp_reg_element_part_t(id bigint, registryelement_id bigint, guid_p text);
CREATE TABLE IF NOT EXISTS epp_reg_discipline_t(id bigint);
CREATE TABLE IF NOT EXISTS epp_reg_base_t(id bigint, guid_p text, title_p text);
CREATE TABLE IF NOT EXISTS eppedugroupcache_t(realedugroup_id bigint, group_id bigint);
"""


@pytest.mark.parametrize("entrypoint", ["parallel", "cli"])
async def test_read_only_import(target, sessions, monkeypatch, entrypoint):
    """Создать закрепление при параллельном импорте и в чистом процессе CLI."""
    source = _test_url("LKS_COURSES_SOURCE_TEST_DSN")
    assert source.database != target.database
    teacher, period, registry, part = (uuid4() for _ in range(4))
    base = int(_group()) * 100
    group = base + 14
    connection = await asyncpg.connect(
        source.set(drivername="postgresql").render_as_string(hide_password=False)
    )
    try:
        await connection.execute(_SOURCE_SCHEMA)
        async with connection.transaction():
            await connection.execute("INSERT INTO course_roles VALUES ($1,$2)", base, teacher.hex)
            await connection.execute("INSERT INTO pps_entry_base_t VALUES ($1)", base)
            await connection.execute(
                "INSERT INTO epp_year_part_t VALUES ($1,$2,$3)", base + 1, base + 2, str(period)
            )
            await connection.execute(
                "INSERT INTO epl_ind_plan_t VALUES ($1,$2,$3,false)", base + 3, base, base + 1
            )
            await connection.executemany(
                "INSERT INTO epl_time_item_edu_load_t VALUES ($1,$2,$3,$4,$5)",
                [(base + 3, base + 4, base + 6, base + 10, base + 2)] * 2,
            )
            await connection.execute(
                "INSERT INTO epl_ind_plan_2_planned_pps_t VALUES ($1,$2,$3)", base + 4, base + 3, base + 5
            )
            await connection.execute("INSERT INTO epl_pl_pps_t VALUES ($1,$2)", base + 5, base)
            await connection.execute(
                "INSERT INTO epl_pl_pps_time_item_t VALUES ($1,$2,$3)", base + 6, base + 5, base + 7
            )
            await connection.execute(
                "INSERT INTO epl_edu_group_time_item_t VALUES ($1,$2,$3)", base + 7, base + 10, base + 8
            )
            await connection.execute(
                "INSERT INTO epl_edu_group_t VALUES ($1,$2,$3,$4)", base + 8, base + 2, base + 10, base + 9
            )
            await connection.execute(
                "INSERT INTO epp_reg_element_part_t VALUES ($1,$2,$3)", base + 10, base + 11, str(part)
            )
            await connection.execute("INSERT INTO epp_reg_discipline_t VALUES ($1)", base + 11)
            await connection.execute(
                "INSERT INTO epp_reg_base_t VALUES ($1,$2,'Курс')", base + 11, str(registry)
            )
            await connection.execute("INSERT INTO eppedugroupcache_t VALUES ($1,$2)", base + 9, group)

        monkeypatch.setattr(settings, "lks_db_dsn", SecretStr(target.render_as_string(hide_password=False)))
        monkeypatch.setattr(
            settings, "tandem_db_dsn", SecretStr(source.render_as_string(hide_password=False))
        )
        with pytest.raises(ApiError) as missing:
            await sync(teacher, period)
        assert missing.value.code == "course_group_missing"
        async with sessions.begin() as session:
            session.add(ScheduleGroup(source_id=str(group)))
        if entrypoint == "cli":
            created = []
            for _ in range(2):
                await asyncio.to_thread(
                    subprocess.run,
                    [
                        sys.executable,
                        "-m",
                        "scripts.sync_courses",
                        "--teacher-id",
                        str(teacher),
                        "--period-id",
                        str(period),
                    ],
                    cwd=BACKEND,
                    env=os.environ
                    | {
                        "APP_ENV": "dev",
                        "LKS_DB_DSN": target.render_as_string(hide_password=False),
                        "TANDEM_DB_DSN": source.render_as_string(hide_password=False),
                    },
                    check=True,
                    timeout=60,
                )
                async with sessions() as session:
                    ids = await session.scalars(select(Offering.id).where(Offering.teacher_id == teacher))
                    created.append(ids.one())
            assert created[0] == created[1]
        else:
            assert await asyncio.gather(sync(teacher, period), sync(teacher, period)) == [1, 1]
        async with sessions() as session:
            one = (await session.scalars(select(Offering).where(Offering.teacher_id == teacher))).one()
            assert one.group_id == str(group) and one.period_id == period
            assert one.curriculum_unit_id == registry
            assert (await session.get(DisciplineOffering, one.id)).part_id == part
            assert (
                await session.scalar(
                    select(TandemOutbox.id).where(
                        TandemOutbox.source_table == "offering", TandemOutbox.record_id == str(one.id)
                    )
                )
                is None
            )
        await connection.execute("INSERT INTO course_roles VALUES ($1,$2)", base, teacher.hex)
        with pytest.raises(ApiError) as ambiguous:
            await sync(teacher, period)
        assert ambiguous.value.code == "course_source_unavailable"
        async with sessions() as session:
            assert (await session.get(DisciplineOffering, one.id)).active
    finally:
        await connection.close()


async def test_large_access_scope(sessions, client, monkeypatch):
    """Проверить обе границы числа параметров asyncpg и фильтрацию до пагинации."""
    actor = User(str(uuid4()), "synthetic", ("teacher",))
    policy = AsyncMock()
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: actor)
    monkeypatch.setitem(app.dependency_overrides, get_course_policy, lambda: policy)
    group, period = _group(), uuid4()
    async with sessions.begin() as session:
        await session.execute(text("SET LOCAL lks.tandem_capture = 'off'"))
        session.add(ScheduleGroup(source_id=group))
        await session.flush()
        await session.execute(
            text("""
            INSERT INTO education.offering (id, teacher_id, group_id, period_id, curriculum_unit_id)
            SELECT gen_random_uuid(), :teacher, :group, :period, gen_random_uuid()
            FROM generate_series(1, 32769)
        """),
            {"group": group, "period": period, "teacher": actor.id},
        )
        await session.execute(
            text("""
            INSERT INTO app.discipline_offering (offering_id, registry_id, part_id, title, active)
            SELECT id, curriculum_unit_id, gen_random_uuid(), 'Курс', true
            FROM education.offering WHERE period_id=:period AND group_id=:group
            """),
            {"period": period, "group": group},
        )
        ids = list(
            await session.scalars(select(Offering.id).where(Offering.group_id == group).order_by(Offering.id))
        )
    try:
        for size in (32765, 32768):
            policy.scope.return_value = frozenset(ids[1 : size + 1])
            response = await client.get("/api/v1/courses?limit=1")
            assert response.status_code == 200 and response.json()[0]["offering_id"] == str(ids[1])
            params = {"group_id": group, "period_id": str(period), "limit": 1, "offset": size - 1}
            last = await client.get("/api/v1/courses", params=params)
            assert last.status_code == 200 and last.json()[0]["offering_id"] == str(ids[size])
            params["period_id"] = str(uuid4())
            assert (await client.get("/api/v1/courses", params=params)).json() == []
        policy.scope.return_value = frozenset()
        assert (await client.get("/api/v1/courses")).json() == []
    finally:
        async with sessions.begin() as session:
            await session.execute(text("SET LOCAL lks.tandem_capture = 'off'"))
            await session.execute(
                delete(DisciplineOffering).where(
                    DisciplineOffering.offering_id.in_(
                        select(Offering.id).where(Offering.period_id == period)
                    )
                )
            )
            await session.execute(
                delete(Offering).where(Offering.period_id == period, Offering.group_id == group)
            )
            await session.execute(delete(ScheduleGroup).where(ScheduleGroup.source_id == group))


async def _submit_leave(sessions, group, student, lesson, independent):
    doc = SickLeave(
        student_id=student,
        from_date=date.today(),
        to_date=date.today(),
        consent_at=datetime.now(UTC),
        status="submitted",
        file_id=uuid4(),
    )
    async with sessions.begin() as session:
        session.add(doc)
        await session.flush()
        session.add(SickLeaveLesson(sick_leave_id=doc.id, lesson_id=lesson))
        session.add(
            SickLeaveNotificationBatch(
                sick_leave_id=doc.id,
                group_id=group,
                queued_at=datetime.now(UTC),
            )
        )
    directory = AsyncMock()
    directory.for_group.return_value = set(independent)
    assert await prepare_one(sessions, directory)
    return doc.id


async def _recipients(session, doc):
    return set(
        await session.scalars(
            select(SickLeaveNotification.recipient_id).where(SickLeaveNotification.sick_leave_id == doc)
        )
    )


async def test_teacher_scope_after_withdrawal(sessions, client, monkeypatch):
    """Снять только преподавательскую область, сохранить историю и вернуть её с тем же UUID."""
    teacher, student, period, registry = (uuid4() for _ in range(4))
    group = _group()
    offering = await _offering(sessions, teacher, period, group, registry)
    source = AsyncMock()
    assignment = Assignment(
        plan_id=1, group_id=int(group), registry_id=registry, part_id=uuid4(), title="Курс"
    )
    actor = User(str(teacher), "synthetic", ("teacher",))
    access = AccessClient(AsyncMock(has_access=AsyncMock(return_value=True)))
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: actor)
    monkeypatch.setitem(app.dependency_overrides, get_access_client, lambda: access)
    base = "/api/v1/journal/offerings"
    url = f"{base}/{offering}"

    async def total():
        response = await client.get(base, params={"group_id": group})
        assert response.status_code == 200
        return response.json()["meta"]["total"]

    async def create(pair):
        return await client.post(
            url + "/lessons",
            json={
                "date": date.today().isoformat(),
                "pair_number": pair,
                "lesson_type": "lecture",
                "extra": True,
                "comment": "Вне расписания",
                "homework": f"Задание {pair}",
            },
        )

    assert await total() == 1
    source.read.return_value = [assignment]
    async with sessions.begin() as session:
        session.add(JournalStudent(id=student, name="Тест", group_id=group))
        await sync_courses(session, source, teacher, period)
    assert (await create(1)).status_code == 201
    async with sessions.begin() as session:
        lesson = await session.scalar(select(Lesson.id).where(Lesson.offering_id == offering))
        other = AuditRecord(
            entity="lesson",
            entity_id=lesson,
            actor_id=teacher,
            action="update",
            after={"offering_id": str(offering), "group_id": _group()},
            created_at=datetime.now(UTC),
        )
        session.add(other)
    previous = await _submit_leave(sessions, group, student, lesson, [])
    source.read.return_value = []
    async with sessions.begin() as session:
        await sync_courses(session, source, teacher, period)
    assert await total() == 0
    assert (await create(2)).status_code == 403
    for endpoint in ("lessons", "grades", "history", "summary"):
        assert (await client.get(f"{url}/{endpoint}")).status_code == 403
    new = await _submit_leave(sessions, group, student, lesson, [])
    explicit = await _submit_leave(sessions, group, student, lesson, [teacher])
    async with sessions() as session:
        assert await _recipients(session, previous) == {teacher}
        assert await _recipients(session, new) == set()
        assert await _recipients(session, explicit) == {teacher}
        assert list(await session.scalars(select(Lesson.homework).where(Lesson.offering_id == offering))) == [
            "Задание 1"
        ]
        service = SickLeaveStaffService(session, access, AsyncMock(), AsyncMock())
        with pytest.raises(ApiError) as denied:
            await service.list(actor, group, 50, None)
        assert denied.value.status_code == 403
    actor = User(str(teacher), "synthetic", ("teacher", "curator"), schedule_group_ids=(group,))
    assert await total() == 1
    assert (await create(2)).status_code == 403
    history = await client.get(url + "/history")
    assert history.status_code == 200 and len(history.json()) == 1
    assert history.json()[0]["id"] != str(other.id)
    actor = User(str(teacher), "synthetic", ("teacher", "methodist"))
    assert await total() == 1
    assert (await create(2)).status_code == 201
    actor = User(str(teacher), "synthetic", ("teacher",))
    source.read.return_value = [assignment]
    async with sessions.begin() as session:
        await sync_courses(session, source, teacher, period)
        assert (await session.get(DisciplineOffering, offering)).active
    assert await total() == 1
    assert (await create(3)).status_code == 201
    async with sessions() as session:
        service = SickLeaveStaffService(session, access, AsyncMock(), AsyncMock())
        assert (await service.get(actor, new, group)).id == new


async def wait_for_update(sessions, pid, request):
    """Не завершать импорт, пока проверяемый запрос не ждёт его блокировки."""
    while True:
        async with sessions() as watcher:
            blocked = await watcher.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE wait_event_type='Lock' "
                    "AND :pid = ANY(pg_blocking_pids(pid)) AND query ILIKE '%FOR UPDATE%')"
                ),
                {"pid": pid},
            )
        assert not request.done()
        if blocked:
            return
        await asyncio.sleep(0.02)


@pytest.mark.parametrize(
    ("restore", "roles", "group_allowed", "expected"),
    [
        pytest.param(False, ("teacher",), True, 403, id="withdraw"),
        pytest.param(True, ("teacher",), True, 200, id="restore"),
        pytest.param(False, ("teacher", "methodist"), True, 200, id="methodist"),
        pytest.param(False, ("teacher", "admin"), True, 200, id="admin"),
        pytest.param(False, ("teacher", "admin"), False, 403, id="group-denied"),
    ],
)
async def test_basis_after_assignment_lock(
    sessions, client, monkeypatch, restore, roles, group_allowed, expected
):
    """Проверить назначение на момент получения блокировки, включая восстановление на том же UUID."""
    teacher, student, period, registry, lesson = (uuid4() for _ in range(5))
    group = _group()
    offering = await _offering(sessions, teacher, period, group, registry)
    assignment = Assignment(
        plan_id=1, group_id=int(group), registry_id=registry, part_id=uuid4(), title="Курс"
    )
    source = AsyncMock()
    source.read.return_value = [assignment]
    async with sessions.begin() as session:
        session.add(JournalStudent(id=student, name="Тест", group_id=group))
        session.add(
            Lesson(id=lesson, offering_id=offering, date=date.today(), pair_number=1, lesson_type="lecture")
        )
        await sync_courses(session, source, teacher, period)
        if restore:
            source.read.return_value = []
            await sync_courses(session, source, teacher, period)
    actor = User(str(teacher), "synthetic", roles)
    provider = AsyncMock(has_access=AsyncMock(side_effect=[True, group_allowed]))
    monkeypatch.setitem(app.dependency_overrides, get_access_client, lambda: AccessClient(provider))
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: actor)
    url = f"/api/v1/journal/offerings/{offering}/attendance-basis"
    item = {"student_id": str(student), "lesson_id": str(lesson), "required": True, "is_class": True}
    payload = {"items": [item], "reason": "Проверка назначения"}
    source.read.return_value = [assignment] if restore else []
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        async with sessions.begin() as importer:
            await sync_courses(importer, source, teacher, period)
            pid = await importer.scalar(text("SELECT pg_backend_pid()"))
            request = tasks.create_task(client.put(url, json=payload))
            await wait_for_update(sessions, pid, request)

    response = request.result()
    assert response.status_code == expected
    if expected == 403:
        assert response.json()["code"] == "insufficient_scope"
    if restore or len(roles) > 1:
        provider.has_access.assert_any_await(str(teacher), "offering", str(offering), "write")
        provider.has_access.assert_any_await(str(teacher), "group", group, "write")
    async with sessions() as session:
        assert (await session.get(DisciplineOffering, offering)).active is restore
        basis = await session.get(GradingAttendanceBasis, (offering, student, lesson))
        assert (basis is not None) == (expected == 200)
        audit = await session.scalars(
            select(AuditRecord.actor_id).where(
                AuditRecord.entity == "attendance_basis", AuditRecord.entity_id == lesson
            )
        )
        assert list(audit) == ([teacher] if expected == 200 else [])
