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
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.course_deps import get_course_policy
from app.core.curriculum_access import require_teacher_progress, require_teacher_write
from app.core.deps import User, get_current_user
from app.core.errors import ApiError
from app.integrations.course_files import CourseFiles
from app.main import app
from app.models.courses import DisciplineOffering, FosVersion, RpdVersion
from app.models.curriculum import PlanItem, TrajectoryAssignment
from app.models.journal import JournalStudent, Lesson, Offering
from app.models.schedule_dictionary import ScheduleDiscipline, ScheduleGroup
from app.models.tandem_outbox import TandemOutbox
from app.schemas.curriculum import CurriculumItemSnapshot, CurriculumSnapshot
from app.services.course_sync import sync_courses
from app.services.curriculum_import import import_confirmed_plan
from app.source.tandem.courses import Assignment
from scripts.sync_courses import sync

pytestmark = pytest.mark.integration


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
        cwd=Path(__file__).resolve().parents[2],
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


async def test_read_only_import(target, sessions, monkeypatch):
    """Пройти реальный SELECT из отдельной базы и параллельное создание нового закрепления."""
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
