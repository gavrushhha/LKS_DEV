"""Сквозная проверка отчёта нагрузки на выделенной синтетической PostgreSQL."""

import asyncio
import json
import os
import shlex
import subprocess
import sys
from collections import deque
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from importlib import import_module
from io import BytesIO
from pathlib import Path
from string import Template
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import asyncpg
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from openpyxl import load_workbook
from pydantic import SecretStr
from pypdf import PdfReader
from sqlalchemy import delete, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.access_deps import get_access_client
from app.core.config import Settings, settings
from app.core.deps import User, get_current_user
from app.core.errors import ApiError
from app.core.report_deps import build_workload_adapter, get_report_data_service
from app.integrations.access import AccessClient
from app.integrations.access_stub import StubAccessProvider, StubPolicy
from app.integrations.statement_files import LocalStatementFiles
from app.main import app
from app.models.journal import Lesson, Offering
from app.models.report_job import ReportJob
from app.models.report_schedule import ReportSchedule
from app.models.schedule_dictionary import ScheduleGroup
from app.repositories.journal_repository import JournalRepository
from app.repositories.report_jobs import ReportJobRepository
from app.services.course_sync import sync_courses
from app.services.report_jobs import ReportJobWorker
from app.services.workload_sync import sync_workload
from app.source.tandem.client import TandemClient
from app.source.tandem.courses import TandemCourseSource
from app.source.tandem.teaching_workload import read_teaching_workload
from scripts import seed_workload
from scripts.upgrade_local_workload import upgrade_local

pytestmark = pytest.mark.integration
BACKEND = Path(__file__).resolve().parents[2]
_SOURCE_SCHEMA = """
CREATE TABLE public.pps_entry_base_t (id bigint PRIMARY KEY);
CREATE TABLE public.personrole_t (id bigint PRIMARY KEY, guid_p text);
CREATE TABLE public.epp_year_part_t (year_id bigint, part_id bigint, guid_p text);
CREATE TABLE public.epp_reg_base_t (id bigint PRIMARY KEY, guid_p text);
CREATE TABLE public.epp_reg_element_part_t (id bigint PRIMARY KEY, registryelement_id bigint, guid_p text);
CREATE TABLE public.epl_ind_plan_t (id bigint PRIMARY KEY, pps_id bigint, eppyear_id bigint, archival_p bool);
CREATE TABLE public.epl_pl_pps_t (id bigint PRIMARY KEY, ppsentry_id bigint);
CREATE TABLE public.epl_pl_pps_time_item_t (id bigint PRIMARY KEY, pps_id bigint, timeitem_id bigint);
CREATE TABLE public.epl_ind_plan_2_planned_pps_t
    (id bigint PRIMARY KEY, indplan_id bigint, plannedpps_id bigint);
CREATE TABLE public.epl_edu_group_time_item_t
    (id bigint PRIMARY KEY, edugroup_id bigint, registryelementpart_id bigint);
CREATE TABLE public.epl_edu_group_t (id bigint PRIMARY KEY, yearpart_id bigint, registryelementpart_id bigint,
    realgroup_id bigint);
CREATE TABLE public.eppedugroupcache_t (realedugroup_id bigint, group_id bigint);
CREATE TABLE public.epl_time_item_edu_load_t (id bigint PRIMARY KEY, indplan_id bigint, yearpart_id bigint,
    eppregistryelementpart_id bigint, eplplannedppstimeitem_id bigint, eplindplan2plannedppsrel_id bigint,
    timeamountaslong_p bigint);
CREATE TABLE public.epl_t_i_exec_edu_load_t (id bigint PRIMARY KEY, epltimeitemeduload_id bigint);
CREATE TABLE public.epl_t_i_exec_t (id bigint PRIMARY KEY, indplan_id bigint,
    timeamountaslong_p bigint, executed_p bool, fixed_p bool);
"""
_SOURCE_DATA = """
INSERT INTO public.pps_entry_base_t VALUES (1), (2);
INSERT INTO public.epl_ind_plan_t VALUES (200, 1, 10, false), (201, 2, 10, false), (202, 1, 10, true);
INSERT INTO public.epl_pl_pps_t VALUES (300, 1), (301, 2), (302, 1);
INSERT INTO public.epl_pl_pps_time_item_t VALUES (400, 300, 600), (401, 301, 600), (402, 302, 601),
    (403, 300, 602), (404, 300, 603);
INSERT INTO public.epl_ind_plan_2_planned_pps_t VALUES (300, 200, 300), (301, 201, 301), (302, 202, 302);
INSERT INTO public.epl_edu_group_time_item_t VALUES (600, 700, 100), (601, 700, 100), (602, 701, 100),
    (603, 702, 100);
INSERT INTO public.epl_edu_group_t VALUES (700, 11, 100, 800), (701, 12, 100, 800), (702, 11, 100, 801);
INSERT INTO public.epl_time_item_edu_load_t VALUES (1, 200, 11, 100, 400, 300, 2400),
    (2, 200, 11, 100, 400, 300, 125), (3, 201, 11, 100, 401, 301, 900000),
    (4, 202, 11, 100, 402, 302, 900000), (5, 200, 12, 100, 403, 300, 900000),
    (6, 200, 11, 100, 404, 300, 900000), (7, 200, NULL, NULL, NULL, NULL, 900000);
INSERT INTO public.epl_t_i_exec_edu_load_t VALUES (1, 1), (2, 2), (3, 1), (4, 1);
INSERT INTO public.epl_t_i_exec_t VALUES (1, 200, 1005, true, false), (2, 200, 100, true, true),
    (3, 200, 9900, false, true), (4, 200, 9900, NULL, false);
"""
_DROP_SOURCE_SCHEMA = """
DROP TABLE public.pps_entry_base_t, public.personrole_t, public.epp_year_part_t, public.epp_reg_base_t,
    public.epp_reg_element_part_t, public.epl_ind_plan_t, public.epl_pl_pps_t, public.epl_pl_pps_time_item_t,
    public.epl_ind_plan_2_planned_pps_t, public.epl_edu_group_time_item_t, public.epl_edu_group_t,
    public.eppedugroupcache_t, public.epl_time_item_edu_load_t, public.epl_t_i_exec_edu_load_t,
    public.epl_t_i_exec_t;
"""


@pytest.fixture
async def workload_world(monkeypatch):
    """Создать синтетические исходные и локальные связи без внешних сервисов."""
    dsn = os.getenv("LKS_WORKLOAD_TEST_DSN", "")
    if not dsn:
        if os.getenv("LKS_RUN_INTEGRATION") == "1":
            pytest.fail("Нужна отдельная PostgreSQL в LKS_WORKLOAD_TEST_DSN")
        pytest.skip("Нужна выделенная PostgreSQL в LKS_WORKLOAD_TEST_DSN")
    url = make_url(dsn)
    assert url.drivername == "postgresql+asyncpg" and (url.database or "").endswith("_test")
    await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=BACKEND,
        env=os.environ | {"APP_ENV": "dev", "LKS_DB_DSN": dsn},
        check=True,
    )
    source = await asyncpg.connect(dsn.replace("postgresql+asyncpg://", "postgresql://", 1))
    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    upstream = TandemClient()
    teacher, outsider, discipline, period = (uuid4() for _ in range(4))
    group_a, group_b, other_group = (str(uuid4().int % 10**18) for _ in range(3))
    primary, linked, foreign = (uuid4() for _ in range(3))
    owner = User(str(teacher), "teacher", ("teacher",))
    provider = AsyncMock(has_access=AsyncMock(return_value=True))
    access = AccessClient(provider)
    monkeypatch.setattr(settings, "app_env", "dev")
    monkeypatch.delenv("REPORT_WORKLOAD_ENABLED", raising=False)
    monkeypatch.setattr(
        settings, "report_workload_enabled", Settings(app_env="dev", _env_file=None).report_workload_enabled
    )
    monkeypatch.setattr(settings, "tandem_db_dsn", SecretStr(dsn))
    monkeypatch.setattr(app.state, "tandem_client", upstream, raising=False)
    monkeypatch.setattr(app.state, "db_sessions", sessions, raising=False)
    monkeypatch.setattr(app.state, "report_worker_available", True, raising=False)
    monkeypatch.setattr(app.state, "access_client", access, raising=False)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: owner)
    created = False
    try:
        async with source.transaction():
            await source.execute(_SOURCE_SCHEMA)
            await source.execute(_SOURCE_DATA)
            await source.executemany(
                "INSERT INTO public.personrole_t VALUES ($1, $2)", [(1, str(teacher)), (2, str(outsider))]
            )
            await source.execute("INSERT INTO public.epp_year_part_t VALUES (10, 11, $1)", str(period))
            await source.execute("INSERT INTO public.epp_reg_base_t VALUES (20, $1)", str(discipline))
            await source.execute(
                "INSERT INTO public.epp_reg_element_part_t VALUES (100, 20, $1)", str(uuid4())
            )
            await source.executemany(
                "INSERT INTO public.eppedugroupcache_t VALUES ($1, $2)",
                [(800, int(group_a)), (800, int(group_a)), (800, int(group_b)), (801, int(other_group))],
            )
        created = True
        async with sessions.begin() as session:
            await session.execute(text("SET LOCAL lks.tandem_capture = 'off'"))
            session.add_all(ScheduleGroup(source_id=group) for group in (group_a, group_b, other_group))
            await session.flush()
            for offering_id, group_id, teacher_id in (
                (primary, group_a, teacher),
                (linked, group_b, teacher),
                (foreign, other_group, outsider),
            ):
                session.add(
                    Offering(
                        id=offering_id,
                        teacher_id=teacher_id,
                        group_id=group_id,
                        curriculum_unit_id=discipline,
                        period_id=period,
                    )
                )
        yield SimpleNamespace(
            source=source,
            owner=owner,
            access=access,
            provider=provider,
            sessions=sessions,
            primary=primary,
            linked=linked,
            foreign=foreign,
            group_a=group_a,
            group_b=group_b,
            period=period,
            teacher=teacher,
            discipline=discipline,
            upstream=upstream,
        )
    finally:
        await upstream.close()
        try:
            if created:
                async with sessions.begin() as session:
                    await session.execute(text("SET LOCAL lks.tandem_capture = 'off'"))
                    await session.execute(delete(ReportJob).where(ReportJob.owner_id == teacher))
                    await session.execute(delete(ReportSchedule).where(ReportSchedule.owner_id == teacher))
                    await session.execute(delete(Offering).where(Offering.id.in_((primary, linked, foreign))))
                    await session.execute(
                        delete(ScheduleGroup).where(
                            ScheduleGroup.source_id.in_((group_a, group_b, other_group))
                        )
                    )
                await source.execute(_DROP_SOURCE_SCHEMA)
        finally:
            await source.close()
            await engine.dispose()


def _report_request(offering, report_format="xlsx"):
    return {"type": "workload", "format": report_format, "params": {"offering_id": str(offering)}}


def _check_xlsx(content, expected=(25.25, 11.05)):
    rows = list(load_workbook(BytesIO(content), read_only=True).active.values)
    assert rows[1:] == [("План, ч", "Факт, ч"), expected]


async def test_workload_http_and_worker(client, workload_world, monkeypatch, tmp_path):
    """Выгрузить полный общий поток каждой группы через HTTP, очередь и скачивание."""
    catalogue = await client.get("/api/v1/reports/types")
    workload = next(item for item in catalogue.json() if item["type"] == "workload")
    assert workload["parameters_schema"]["required"] == ["offering_id"]
    request = _report_request(workload_world.primary)
    primary = await client.post("/api/v1/reports/export", json=request)
    linked = await client.post("/api/v1/reports/export", json=_report_request(workload_world.linked))
    assert primary.status_code == linked.status_code == 200
    _check_xlsx(primary.content)
    _check_xlsx(linked.content)

    methodist = User(str(uuid4()), "methodist", ("methodist",))
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: methodist)
    pdf = await client.post("/api/v1/reports/export", json=_report_request(workload_world.primary, "pdf"))
    assert pdf.status_code == 200 and pdf.headers["content-type"] == "application/pdf"
    text_page = PdfReader(BytesIO(pdf.content)).pages[0].extract_text()
    assert all(value in text_page for value in ("План, ч", "Факт, ч", "25.25", "11.05"))
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: workload_world.owner)

    forbidden = await client.post("/api/v1/reports/export", json=_report_request(workload_world.foreign))
    assert forbidden.status_code == 403
    dates = await client.post(
        "/api/v1/reports/export", json={**request, "params": {**request["params"], "from": "2026-09-01"}}
    )
    assert dates.status_code == 422 and dates.json()["code"] == "report_period_unsupported"

    files = LocalStatementFiles(tmp_path)
    monkeypatch.setattr(app.state, "statement_files", files, raising=False)
    schedule = await client.post(
        "/api/v1/reports/dev/schedules", json={"cron_expression": "0 8 * * 1-5", "request": request}
    )
    assert schedule.status_code == 201
    queued = await client.post(f"/api/v1/reports/dev/schedules/{schedule.json()['id']}/run")
    assert queued.status_code == 202
    async with workload_world.sessions() as queue_session, workload_world.sessions() as session:
        adapter = build_workload_adapter(app, session, workload_world.access)
        worker = ReportJobWorker(
            ReportJobRepository(queue_session),
            AsyncMock(resolve=AsyncMock(return_value=workload_world.owner)),
            get_report_data_service(AsyncMock(), adapter),
            files,
        )
        assert await worker.run_once()
    job_id = UUID(queued.json()["job_id"])
    downloaded = await client.get(f"/api/v1/reports/jobs/{job_id}/download")
    assert downloaded.status_code == 200
    _check_xlsx(downloaded.content)
    workload_world.provider.has_access.side_effect = lambda _user, kind, identifier, _action: (
        (kind, identifier) != ("group", workload_world.group_a)
    )
    rejected = await client.get(f"/api/v1/reports/jobs/{job_id}/download")
    assert rejected.status_code == 403


async def test_workload_without_confirmed_execution_has_zero_fact(client, workload_world):
    """Оставить известный план и вернуть ноль при отсутствии подтверждённых часов."""
    await workload_world.source.execute("UPDATE public.epl_t_i_exec_t SET executed_p = false")
    response = await client.post("/api/v1/reports/export", json=_report_request(workload_world.primary))
    assert response.status_code == 200
    _check_xlsx(response.content, (25.25, 0))


@pytest.mark.parametrize("wrong_part", [None, 101], ids=["missing-part", "conflicting-part"])
async def test_workload_checks_group_bound_rows_before_summing(client, workload_world, wrong_part):
    """Найти строку по группе и отклонить отсутствующую или конфликтующую часть."""
    source = workload_world.source
    async with source.transaction():
        await source.execute("INSERT INTO public.epl_edu_group_time_item_t VALUES (699, 700, $1)", wrong_part)
        await source.execute("INSERT INTO public.epl_pl_pps_time_item_t VALUES (499, 300, 699)")
        await source.execute(
            """
            UPDATE public.epl_time_item_edu_load_t
            SET eppregistryelementpart_id = $1, eplplannedppstimeitem_id = 499
            WHERE id = 1
            """,
            wrong_part,
        )

    request = _report_request(workload_world.primary)
    rejected = await client.post("/api/v1/reports/export", json=request)
    assert rejected.status_code == 503 and rejected.json()["code"] == "report_workload_unmapped"
    assert "content-disposition" not in rejected.headers

    async with source.transaction():
        await source.execute(
            """
            UPDATE public.epl_time_item_edu_load_t
            SET eppregistryelementpart_id = 100
            WHERE id = 1
            """
        )
        await source.execute(
            "UPDATE public.epl_edu_group_time_item_t SET registryelementpart_id = 100 WHERE id = 699"
        )
    restored = await client.post("/api/v1/reports/export", json=request)
    assert restored.status_code == 200
    _check_xlsx(restored.content)


@pytest.mark.parametrize("unavailable", ["disabled", "no-dsn", "no-client"])
async def test_unavailable_workload_stops_http_schedules_worker_and_download(
    client, workload_world, monkeypatch, unavailable
):
    """Закрыть все пути нагрузки при отключении или неполной конфигурации источника."""
    connect = AsyncMock()
    monkeypatch.setattr(app.state.tandem_client, "connect", connect)
    if unavailable == "disabled":
        monkeypatch.setattr(settings, "report_workload_enabled", False)
    elif unavailable == "no-dsn":
        monkeypatch.setattr(settings, "tandem_db_dsn", SecretStr(""))
    else:
        monkeypatch.delattr(app.state, "tandem_client")
    files = AsyncMock()
    monkeypatch.setattr(app.state, "statement_files", files, raising=False)

    request = _report_request(workload_world.primary)
    owner_id = UUID(workload_world.owner.id)
    schedule_id, queued_id, ready_id = uuid4(), uuid4(), uuid4()
    async with workload_world.sessions.begin() as session:
        session.add(
            ReportSchedule(id=schedule_id, owner_id=owner_id, cron_expression="0 8 * * 1-5", request=request)
        )
        session.add_all(
            (
                ReportJob(
                    id=queued_id,
                    owner_id=owner_id,
                    request_hash="queued-workload",
                    request=request,
                    status="queued",
                ),
                ReportJob(
                    id=ready_id,
                    owner_id=owner_id,
                    request_hash="ready-workload",
                    request=request,
                    status="done",
                    file_key="synthetic/workload.xlsx",
                    expires_at=datetime.now(UTC) + timedelta(hours=1),
                ),
            )
        )

    catalogue = await client.get("/api/v1/reports/types")
    assert catalogue.status_code == 200
    assert {item["type"] for item in catalogue.json()} == {"grades", "attendance"}
    exported = await client.post("/api/v1/reports/export", json=request)
    created = await client.post(
        "/api/v1/reports/dev/schedules", json={"cron_expression": "0 8 * * 1-5", "request": request}
    )
    started = await client.post(f"/api/v1/reports/dev/schedules/{schedule_id}/run")
    downloaded = await client.get(f"/api/v1/reports/jobs/{ready_id}/download")
    for response in (exported, created, started, downloaded):
        assert response.status_code == 503 and response.json()["code"] == "report_source_unavailable"
        assert "content-disposition" not in response.headers

    async with workload_world.sessions() as queue_session, workload_world.sessions() as session:
        worker = ReportJobWorker(
            ReportJobRepository(queue_session),
            AsyncMock(resolve=AsyncMock(return_value=workload_world.owner)),
            get_report_data_service(AsyncMock(), build_workload_adapter(app, session, workload_world.access)),
            files,
        )
        assert await worker.run_once()

    status = await client.get(f"/api/v1/reports/jobs/{queued_id}")
    assert status.status_code == 200
    assert status.json()["status"] == "failed"
    assert status.json()["error_code"] == "report_source_unavailable"
    connect.assert_not_awaited()
    files.get.assert_not_awaited()
    files.put.assert_not_awaited()


@pytest.mark.parametrize(
    "invalid_source",
    [
        "UPDATE public.epl_edu_group_t SET realgroup_id = NULL WHERE id = 700",
        "UPDATE public.epl_time_item_edu_load_t SET yearpart_id = NULL WHERE id = 1",
        "UPDATE public.epl_time_item_edu_load_t SET eplindplan2plannedppsrel_id = NULL WHERE id = 1",
        "UPDATE public.epl_pl_pps_t SET ppsentry_id = 2 WHERE id = 300",
        "DELETE FROM public.epl_time_item_edu_load_t WHERE id IN (1, 2)",
        "UPDATE public.epl_t_i_exec_t SET timeamountaslong_p = NULL WHERE id = 1",
    ],
)
async def test_workload_rejects_unconfirmed_source_instead_of_partial_total(
    client, workload_world, invalid_source
):
    """Отклонить неполную или неподтверждённую нагрузку выбранной группы."""
    await workload_world.source.execute(invalid_source)
    response = await client.post("/api/v1/reports/export", json=_report_request(workload_world.primary))
    assert response.status_code == 503 and response.json()["code"] == "report_workload_unmapped"
    assert "content-disposition" not in response.headers


_TEACHING_SOURCE = """
ALTER TABLE public.epp_year_part_t ADD COLUMN id bigint DEFAULT 12;
CREATE TABLE public.epp_year_epp_t(id bigint PRIMARY KEY, starteducationdate_p date);
CREATE TABLE public.epp_c_week_characteristics_t(eppyear_id bigint,datefrom_p date,dateto_p date);
INSERT INTO public.epp_year_epp_t VALUES (10,'2022-09-01');
INSERT INTO public.epp_c_week_characteristics_t VALUES (10,'2022-09-01','2023-08-27');
ALTER TABLE public.epl_pl_pps_t ADD COLUMN staffrateaslong_p bigint DEFAULT 5000,
    ADD COLUMN workperiodrateaslong_p bigint DEFAULT 10000, ADD COLUMN employeepost_id bigint DEFAULT 90;
CREATE TABLE public.paymenttype_t(id bigint PRIMARY KEY,code_p text);
CREATE TABLE public.paymentunit_t(id bigint PRIMARY KEY,code_p text);
CREATE TABLE public.payment_t(id bigint PRIMARY KEY,type_id bigint,paymentunit_id bigint);
CREATE TABLE public.employeepayment_t(id bigint PRIMARY KEY, employeepost_id bigint,payment_id bigint,
    begindate_p date, enddate_p date,amount_p float8, paymentvalue_p float8);
INSERT INTO public.paymenttype_t VALUES(1,'3'),(2,'5'),(3,'7');
INSERT INTO public.paymentunit_t VALUES(1,'1'),(2,'2'),(3,'3'),(4,'4');
INSERT INTO public.payment_t VALUES(1,1,1),(2,2,2),(3,2,3),(4,1,4),(5,3,1);
INSERT INTO public.employeepayment_t VALUES(1,90,1,'2022-01-01','2022-09-01',1000.75,1000.75),
    (2,90,2,'2022-10-10',NULL,NULL,5),(3,90,3,'2022-12-31',NULL,NULL,0.1),
    (4,90,4,'2022-11-01',NULL,NULL,1),(5,90,5,'2022-12-01',NULL,50,50),
    (6,91,1,'2022-12-01',NULL,100,100),(7,90,1,'2023-01-01',NULL,50,50);
CREATE TABLE public.sc_bell(id bigint PRIMARY KEY, periodduration_p int);
CREATE TABLE public.sc_bell_entry(id bigint PRIMARY KEY,schedule_id bigint,starttime_p int,endtime_p int);
CREATE TABLE public.epp_group_type_t(id bigint PRIMARY KEY, code_p text);
INSERT INTO public.epp_group_type_t VALUES (1,'lecture'),(2,'practice');
ALTER TABLE public.epl_time_item_edu_load_t ADD COLUMN eppgrouptype_id bigint DEFAULT 1;
UPDATE public.epl_time_item_edu_load_t SET eppgrouptype_id=2 WHERE id=2;
CREATE TABLE public.epp_real_edu_group_t(id bigint PRIMARY KEY,yearpart_id bigint,activitypart_id bigint,
    type_id bigint DEFAULT 1);
CREATE TABLE public.timetableversion_t(id bigint PRIMARY KEY,primary_p bool,archival_p bool,
    datefrom_p date,dateto_p date);
CREATE TABLE public.ttevent_t(id bigint PRIMARY KEY,date_p date, starttime_p int,endtime_p int,
    bellentry_id bigint,bell_id bigint,timetableversion_id bigint);
CREATE TABLE public.ttevent2realedugroup_t(event_id bigint,realedugroup_id bigint);
CREATE TABLE public.ttevent2pps_t(event_id bigint,pps_id bigint);
CREATE TABLE public.excludestuextract_t(id bigint PRIMARY KEY, date_p date);
CREATE TABLE public.excludestulistextract_t(id bigint PRIMARY KEY, excludedate_p date);
CREATE TABLE public.abstractstudentextract_t(id bigint PRIMARY KEY, entity_id bigint, committed_p boolean);
CREATE TABLE public.studentstatus_t(id bigint PRIMARY KEY, shorttitle_p text);
CREATE TABLE public.stud_prop_history_element_t(id bigint PRIMARY KEY,
    statuslink_id bigint, grouplink_id bigint);
CREATE TABLE public.com_abs_history_element_t(id bigint PRIMARY KEY, owner_id bigint,
    datefrom_p timestamp, dateto_p timestamp);
CREATE TABLE public.epp_rgrp_row_t(group_id bigint, student_id bigint, removaldate_p date);
INSERT INTO public.studentstatus_t VALUES (1,'а'),(2,'аоб'),(3,'отчислен');
INSERT INTO public.com_abs_history_element_t
    SELECT id,id,'2021-01-01'::date,NULL FROM generate_series(1,6) id;
INSERT INTO public.epp_rgrp_row_t VALUES (800,1,NULL),(800,2,NULL),(800,3,NULL),(801,4,NULL),
    (801,5,'2022-01-01'),(801,6,NULL);
INSERT INTO public.excludestuextract_t VALUES (40,'2022-09-09');
INSERT INTO public.abstractstudentextract_t VALUES (40,4,true);
INSERT INTO public.sc_bell VALUES(1,2),(2,1);
INSERT INTO public.sc_bell_entry VALUES(1,1,500,580),(2,2,610,640);
INSERT INTO public.epp_real_edu_group_t VALUES(800,12,100),(801,12,100);
INSERT INTO public.timetableversion_t VALUES(1,true,false,NULL,NULL),(2,true,true,NULL,NULL),
    (3,false,false,NULL,NULL),(4,true,false,'2022-09-20',NULL);
INSERT INTO public.ttevent_t VALUES(1,'2022-09-01',500,580,1,1,1),(2,'2022-12-31',610,640,2,2,1),
    (3,'2022-09-05',500,580,1,1,2),(4,'2022-09-06',500,580,1,1,3),
    (5,'2022-09-07',500,580,1,1,4),(6,'2022-09-08',500,580,1,1,1),
    (7,'2022-09-09',500,580,1,1,1),(8,'2022-08-31',500,580,1,1,1),(9,'2023-01-01',500,580,1,1,1),
    (10,'2099-01-02',500,580,1,1,1);
INSERT INTO public.ttevent2pps_t SELECT id,CASE WHEN id=6 THEN 2 ELSE 1 END FROM public.ttevent_t;
INSERT INTO public.ttevent2realedugroup_t
    SELECT id,CASE WHEN id=7 THEN 801 ELSE 800 END FROM public.ttevent_t;
INSERT INTO public.ttevent2realedugroup_t VALUES(1,800);
INSERT INTO public.ttevent2pps_t VALUES(2,1);
"""


async def _import_courses(world):
    async with world.sessions.begin() as session:
        await session.execute(text("SET LOCAL lock_timeout='2s'"))
        return await sync_courses(session, TandemCourseSource(world.upstream), world.teacher, world.period)


@pytest.fixture
async def teaching_world(workload_world, monkeypatch, client):
    """Дополнить синтетическую схему расписанием и назначениями выплат."""
    world = workload_world
    monkeypatch.setattr("app.source.tandem.client._requests", deque())
    monkeypatch.delitem(app.dependency_overrides, get_current_user)
    monkeypatch.setattr(
        app.state,
        "identity_provider",
        AsyncMock(authenticate=AsyncMock(return_value=world.owner)),
        raising=False,
    )
    client.headers["Authorization"] = "Bearer " + uuid4().hex
    async with world.source.transaction():
        await world.source.execute(_TEACHING_SOURCE)
        await world.source.executemany(
            "INSERT INTO public.stud_prop_history_element_t VALUES ($1,$2,$3)",
            [
                (i, status, int(group))
                for i, status, group in (
                    (1, 1, world.group_a),
                    (2, 2, world.group_b),
                    (3, 1, world.group_a),
                    (4, 1, world.group_a),
                    (5, 1, world.group_b),
                    (6, 3, world.group_b),
                )
            ],
        )
        await world.source.execute("""
            ALTER TABLE public.epp_reg_base_t ADD COLUMN title_p text DEFAULT 'Дисциплина';
            CREATE TABLE public.epp_reg_discipline_t(id bigint PRIMARY KEY);
            INSERT INTO public.epp_reg_discipline_t VALUES(20);
            DELETE FROM public.epl_time_item_edu_load_t WHERE id=6;
        """)
    try:
        assert await _import_courses(world) == 2
        yield world
    finally:
        await world.source.execute(
            "DELETE FROM app.discipline_offering WHERE offering_id IN ($1,$2)", world.primary, world.linked
        )
        await world.source.execute("DROP TABLE public.epp_reg_discipline_t")
        await world.source.execute("DELETE FROM app.workload_snapshot WHERE teacher_id=$1", world.teacher)
        await world.source.execute("DELETE FROM app.workload_plan WHERE teacher_id=$1", world.teacher)
        await world.source.execute("""
            DROP TABLE public.epp_group_type_t, public.paymenttype_t, public.paymentunit_t,
            public.payment_t,public.employeepayment_t,
            public.sc_bell,public.sc_bell_entry,public.epp_real_edu_group_t,public.timetableversion_t,
            public.ttevent_t,public.ttevent2realedugroup_t,public.ttevent2pps_t,
            public.excludestuextract_t, public.excludestulistextract_t, public.abstractstudentextract_t,
            public.studentstatus_t,public.stud_prop_history_element_t,public.com_abs_history_element_t,
            public.epp_rgrp_row_t
            ,public.epp_year_epp_t, public.epp_c_week_characteristics_t
        """)


async def _sync_teaching(world, start=date(2022, 9, 1), end=date(2022, 12, 31)):
    async with world.sessions() as session:
        await sync_workload(session, world.upstream, world.teacher, world.period, start, end)


async def _cli(world, *, expected=0):
    dsn = os.environ["LKS_WORKLOAD_TEST_DSN"]
    # Выполняем аргументы из рабочего шаблона без Docker и регистрации системного задания.
    template = (BACKEND.parent / "infra/cron/workload.crontab").read_text(encoding="utf-8")
    job = next(line for line in template.splitlines() if line.startswith("17 * * * * "))
    command = job.split('docker compose -p "$LKS_PROJECT" exec -T api python ', 1)[1].split(" >> ", 1)[0]
    arguments = Template(command).substitute(
        TEACHER_ID=world.teacher,
        PERIOD_ID=world.period,
        DATE_FROM="2022-09-01",
        DATE_TO="2022-12-31",
    )
    result = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, *shlex.split(arguments)],
        cwd=BACKEND,
        env=os.environ
        | {"PYTHONIOENCODING": "utf-8", "APP_ENV": "dev", "LKS_DB_DSN": dsn, "TANDEM_DB_DSN": dsn},
        capture_output=True,
        encoding="utf-8",
    )
    assert result.returncode == expected, result.stderr
    return [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]


async def test_teaching_workload_api_export_and_sync(client, teaching_world):
    """Сверить CLI, параллельный повтор, итоги общего потока, ставки и актуальное право на файл."""
    world = teaching_world
    params = {"teacher_id": str(world.teacher), "period_id": str(world.period)}
    url = "/api/v1/workload"
    assert (await client.get(url, params=params)).status_code == 503
    await _cli(world)
    await asyncio.gather(_sync_teaching(world), _sync_teaching(world))
    response = await client.get(url, params=params)
    assert response.status_code == 200
    data = response.json()
    expected = {"planned_hours": "25.25", "actual_hours": "3", "delta_hours": "-22.25"}
    assert data["totals"] == expected
    assert {row["offering_id"] for row in data["disciplines"]} == {str(world.primary), str(world.linked)}
    for row in data["disciplines"]:
        assert row == expected | {
            "offering_id": row["offering_id"],
            "curriculum_unit_id": str(world.discipline),
        }
    assert data["rates"] == [{"staff_rate": "0.5", "period_fraction": "1"}]
    assert [p["unit"] for p in data["supplements"]] == [
        "rub",
        "base_percent",
        "base_factor",
        "monthly_fund_percent",
    ]
    assert data["supplements"][0]["amount_rub"] == "1000.75"
    assert data["supplements"][1]["amount_rub"] is None
    assert (
        await world.source.fetchval(
            "SELECT count(*) FROM app.workload_plan WHERE teacher_id=$1", world.teacher
        )
        == 2
    )
    single = await client.get(url, params=params | {"offering_id": str(world.linked)})
    assert len(single.json()["disciplines"]) == 1
    assert single.json()["totals"] == expected
    export = await client.get(url + "/export", params=params)
    assert export.status_code == 200 and "no-store" in export.headers["cache-control"]
    book = load_workbook(BytesIO(export.content))
    assert [row[2:] for row in list(book.active.values)[3:]] == [(25.25, 3, -22.25)] * 3
    assert list(book["Ставки"].values)[1:] == [(0.5, 1)]
    assert [row[3:5] for row in list(book["Доплаты"].values)[1:]] == [
        (1000.75, 1000.75),
        (None, 5),
        (None, 0.1),
        (None, 1),
    ]
    for path in (url, url + "/export"):
        denied = await client.get(path, params=params | {"teacher_id": str(uuid4())})
        assert denied.status_code == 403 and "content-disposition" not in denied.headers
        assert (await client.get(path, params=params | {"period_id": str(uuid4())})).status_code == 403
    world.provider.has_access.side_effect = [True] * 5 + [False]
    revoked = await client.get(url + "/export", params=params)
    assert revoked.status_code == 403 and "content-disposition" not in revoked.headers


async def test_teaching_workload_replacement_and_rollback(client, teaching_world):
    """Исключить частичную выдачу и учесть снятие занятия."""
    world = teaching_world
    url = "/api/v1/workload"
    params = {"teacher_id": str(world.teacher), "period_id": str(world.period)}
    await _sync_teaching(world)
    original = (await client.get(url, params=params)).json()
    await world.source.execute("""
        UPDATE public.epl_time_item_edu_load_t SET timeamountaslong_p=100 WHERE id=1;
        UPDATE public.sc_bell SET periodduration_p=NULL WHERE id=1;
    """)
    with pytest.raises(ApiError, match="workload_unmapped"):
        await _sync_teaching(world)
    assert (await client.get(url, params=params)).json() == original
    await world.source.execute("""
        DELETE FROM public.ttevent_t WHERE id=1;
        UPDATE public.sc_bell SET periodduration_p=2 WHERE id=1;
        UPDATE public.epl_pl_pps_t SET staffrateaslong_p=NULL WHERE id=300;
    """)
    await _sync_teaching(world)
    data = (await client.get(url, params=params)).json()
    assert data["totals"] == {"planned_hours": "2.25", "actual_hours": "1", "delta_hours": "-1.25"}
    assert data["rates"][0]["staff_rate"] is None
    async with world.source.transaction():
        await world.source.execute("SET LOCAL lks.tandem_capture = 'off'")
        await world.source.execute(
            "UPDATE education.offering SET group_id=$1 WHERE id=$2", world.group_a, world.linked
        )
    with pytest.raises(ApiError, match="workload_ambiguous"):
        await _sync_teaching(world)
    assert (await client.get(url, params=params)).status_code == 503


async def test_teaching_workload_period(client, teaching_world, monkeypatch):
    """Сверить год, защиту границ периода и исключение незавершённых занятий."""
    world = teaching_world
    url = "/api/v1/workload"
    params = {"teacher_id": str(world.teacher), "period_id": str(world.period)}
    with pytest.raises(ApiError, match="workload_period_outside_year"):
        await _sync_teaching(world, date(2099, 1, 1), date(2099, 1, 3))
    assert (await client.get(url, params=params)).status_code == 503
    clock = SimpleNamespace(now=lambda tz: datetime(2022, 9, 1, 9, 39, tzinfo=tz))
    monkeypatch.setattr("app.services.workload_sync.datetime", clock)
    await _sync_teaching(world)
    assert (await client.get(url, params=params)).json()["totals"]["actual_hours"] == "0"
    clock.now = lambda tz: datetime(2022, 9, 1, 9, 40, tzinfo=tz)
    await _sync_teaching(world)
    original = (await client.get(url, params=params)).json()
    assert original["totals"]["actual_hours"] == "2"
    with pytest.raises(ApiError, match="workload_period_conflict"):
        await _sync_teaching(world, date(2022, 9, 2), date(2022, 12, 31))
    with pytest.raises(ApiError, match="workload_period_outside_year"):
        await _sync_teaching(world, date(2022, 9, 1), date(2023, 8, 28))
    assert (await client.get(url, params=params)).json() == original


async def test_teaching_group_membership_on_event_date(client, teaching_world):
    """Отбирать один поток на дату занятия при расхождении истории с кэшем плана."""
    world = teaching_world
    params = {"teacher_id": str(world.teacher), "period_id": str(world.period)}
    await world.source.execute("""
        UPDATE public.com_abs_history_element_t SET dateto_p='2022-09-02' WHERE owner_id in (1,3);
        UPDATE public.abstractstudentextract_t SET committed_p=false WHERE entity_id=4;
        INSERT INTO public.epp_real_edu_group_t VALUES(802,12,999);
        INSERT INTO public.epp_rgrp_row_t VALUES (802,2,NULL);
        INSERT INTO public.ttevent2realedugroup_t VALUES (7,802);
    """)
    await _sync_teaching(world)
    data = (await client.get("/api/v1/workload", params=params)).json()
    actual = {row["offering_id"]: row["actual_hours"] for row in data["disciplines"]}
    # Первая группа видит события 1 и 7 по истории, вторая — 1 и 2. Чужая часть 802 не расширяет область.
    assert actual == {str(world.primary): "4", str(world.linked): "3"}
    assert data["totals"]["actual_hours"] == "5"


async def test_teaching_different_disciplines_and_period_scope(client, teaching_world):
    """Разделить назначения двух дисциплин и исключить чужой период при общем преподавателе."""
    world = teaching_world
    source = world.source
    url = "/api/v1/workload"
    params = {"teacher_id": str(world.teacher), "period_id": str(world.period)}
    subject, part, second, other_period = (uuid4() for _ in range(4))
    async with source.transaction():
        await source.execute("INSERT INTO public.epp_reg_base_t (id,guid_p) VALUES (21,$1)", str(subject))
        await source.execute("INSERT INTO public.epp_reg_discipline_t VALUES (21)")
        await source.execute("INSERT INTO public.epp_reg_element_part_t VALUES (101,21,$1)", str(part))
        await source.execute("INSERT INTO public.eppedugroupcache_t VALUES (802,$1)", int(world.group_a))
        await source.execute("""
            INSERT INTO public.epl_edu_group_t VALUES(703,11,101,802);
            INSERT INTO public.epl_edu_group_time_item_t VALUES(604,703,101);
            INSERT INTO public.epl_pl_pps_time_item_t VALUES(405,300,604);
            INSERT INTO public.epl_time_item_edu_load_t VALUES (8,200,11,101,405,300,50);
            INSERT INTO public.epp_real_edu_group_t VALUES(802,12,101);
            INSERT INTO public.epp_rgrp_row_t VALUES (802,1,NULL);
            INSERT INTO public.ttevent2realedugroup_t VALUES(7,802);
            SET LOCAL lks.tandem_capture = 'off';
        """)
        await source.executemany(
            """INSERT INTO education.offering(id,teacher_id,period_id,curriculum_unit_id,group_id)
               VALUES ($1,$2,$3,$4,$5)""",
            [
                (second, world.teacher, world.period, part, world.group_a),
                (other_period, world.teacher, uuid4(), subject, world.group_a),
            ],
        )
    try:
        assert await _import_courses(world) == 3
        await _sync_teaching(world)
        response = await client.get(url, params=params)
        data = response.json()
        assert data["totals"] == {"planned_hours": "25.75", "actual_hours": "5", "delta_hours": "-20.75"}
        assert len(data["rates"]) == 1 and len(data["supplements"]) == 4
        single = (await client.get(url, params=params | {"offering_id": str(second)})).json()
        assert single["totals"] == {"planned_hours": "0.5", "actual_hours": "2", "delta_hours": "1.5"}
        assert single["disciplines"][0]["curriculum_unit_id"] == str(part)
        assert (await client.get(url, params=params | {"offering_id": str(other_period)})).status_code == 403
    finally:
        async with source.transaction():
            await source.execute("SET LOCAL lks.tandem_capture = 'off'")
            await source.execute("DELETE FROM app.discipline_offering WHERE offering_id=$1", second)
            await source.execute("DELETE FROM app.workload_snapshot WHERE offering_id=$1", second)
            await source.execute("DELETE FROM education.offering WHERE id IN ($1,$2)", second, other_period)


async def test_teaching_restored_offering_requires_new_snapshot(client, teaching_world):
    """После замены полного снимка прежние план и факт не возвращаются при восстановлении UUID."""
    world = teaching_world
    params = {"teacher_id": str(world.teacher), "period_id": str(world.period)}
    filtered = params | {"offering_id": str(world.linked)}
    url = "/api/v1/workload"
    await _sync_teaching(world)
    assert (await client.get(url, params=filtered)).json()["totals"]["actual_hours"] == "3"
    await world.source.execute("DELETE FROM public.eppedugroupcache_t WHERE group_id=$1", int(world.group_b))
    assert await _import_courses(world) == 1
    await world.source.execute("""
        DELETE FROM public.ttevent_t WHERE id=1;
        UPDATE public.epl_time_item_edu_load_t SET timeamountaslong_p=100 WHERE id=1;
    """)
    await _sync_teaching(world)
    assert (await client.get(url, params=filtered)).status_code == 403
    await world.source.execute("INSERT INTO public.eppedugroupcache_t VALUES (800,$1)", int(world.group_b))
    for count in (2, 1):
        if count == 1:
            await world.source.execute(
                "DELETE FROM public.eppedugroupcache_t WHERE group_id=$1", int(world.group_a)
            )
        assert await _import_courses(world) == count
        for query in (params, filtered):
            for path in (url, url + "/export"):
                response = await client.get(path, params=query)
                assert response.status_code == 503 and response.json()["code"] == "workload_outdated"
                assert "content-disposition" not in response.headers

    await _sync_teaching(world)
    for query in (params, filtered):
        data = (await client.get(url, params=query)).json()
        assert data["totals"] == {"planned_hours": "2.25", "actual_hours": "1", "delta_hours": "-1.25"}
        export = await client.get(url + "/export", params=query)
        assert list(load_workbook(BytesIO(export.content)).active.values)[-1][2:] == (2.25, 1, -1.25)


@pytest.mark.parametrize("change", ["active", "part_id", "registry_id", "curriculum_unit_id"])
async def test_teaching_binding_changes_during_read(teaching_world, monkeypatch, change):
    """Изменение состава или ключей каталога в ходе импорта отменяет публикацию всего снимка."""
    world = teaching_world
    published = (
        "SELECT offering_id,last_sync_at FROM app.workload_snapshot WHERE teacher_id=$1 ORDER BY offering_id"
    )
    await _sync_teaching(world)
    before = await world.source.fetch(published, world.teacher)
    changed = False

    async def read_and_change(*args):
        nonlocal changed
        result = await read_teaching_workload(*args)
        if not changed:
            async with world.source.transaction():
                await world.source.execute("SET LOCAL lks.tandem_capture='off'")
                await world.source.execute("SET LOCAL lock_timeout='1s'")
                await world.source.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended($1,0))",
                    f"lks.courses:{world.teacher}:{world.period}",
                )
                statements = {
                    "active": "UPDATE app.discipline_offering SET active=false WHERE offering_id=$1",
                    "part_id": """UPDATE app.discipline_offering SET part_id=gen_random_uuid()
                                  WHERE offering_id=$1""",
                    "registry_id": """UPDATE app.discipline_offering SET registry_id=gen_random_uuid()
                                      WHERE offering_id=$1""",
                    "curriculum_unit_id": """UPDATE education.offering
                                             SET curriculum_unit_id=gen_random_uuid() WHERE id=$1""",
                }
                await world.source.execute(statements[change], world.linked)
            changed = True
        return result

    monkeypatch.setattr("app.services.workload_sync.read_teaching_workload", read_and_change)
    with pytest.raises(ApiError, match="workload_offerings_changed"):
        await _sync_teaching(world)
    assert changed and await world.source.fetch(published, world.teacher) == before


async def test_teaching_sync_allows_journal_and_serializes_imports(client, teaching_world, monkeypatch):
    """Журнал пишет во время ожидания источника, а второй импорт читает уже обновлённый план."""
    world = teaching_world
    waiting, resume = asyncio.Event(), asyncio.Event()
    reads = []

    async def pause_first_read(*args):
        result = await read_teaching_workload(*args)
        reads.append(asyncio.current_task())
        if not waiting.is_set():
            waiting.set()
            await resume.wait()
        return result

    monkeypatch.setattr("app.services.workload_sync.read_teaching_workload", pause_first_read)
    async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
        first = tasks.create_task(_sync_teaching(world))
        await waiting.wait()
        async with world.sessions() as session:
            await session.execute(text("SET LOCAL lock_timeout='1s'"))
            await session.execute(text("SET LOCAL lks.tandem_capture='off'"))
            lesson = Lesson(
                offering_id=world.primary, date=date(2022, 9, 1), pair_number=1, lesson_type="lecture"
            )
            await JournalRepository(session).create_lesson(lesson)
            assert lesson.id is not None
            await session.rollback()

        second = tasks.create_task(_sync_teaching(world))
        waiting_for_lock = """
            SELECT EXISTS (
              SELECT FROM pg_locks WHERE locktype='advisory' AND NOT granted
                AND database=(SELECT oid FROM pg_database WHERE datname=current_database())
            )
        """
        for _ in range(300):
            if await world.source.fetchval(waiting_for_lock):
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("Второй импорт не дождался блокировки первого")
        assert reads == [first]
        await world.source.execute(
            "UPDATE public.epl_time_item_edu_load_t SET timeamountaslong_p=100 WHERE id=1"
        )
        resume.set()

    assert reads == [first, first, second, second]
    params = {"teacher_id": str(world.teacher), "period_id": str(world.period)}
    response = await client.get("/api/v1/workload", params=params)
    assert response.json()["totals"]["planned_hours"] == "2.25"


@pytest.mark.parametrize("intermediate", ["none", "empty_sync", "keep_one"])
async def test_teaching_snapshot_invalidated_by_course_import(client, teaching_world, intermediate):
    """Снять и вернуть UUID с промежуточным импортом часов и без него."""
    world = teaching_world
    url = "/api/v1/workload"
    params = {"teacher_id": str(world.teacher), "period_id": str(world.period)}
    await _sync_teaching(world)
    assert await _import_courses(world) == 2
    assert (await client.get(url, params=params)).status_code == 200
    if intermediate == "keep_one":
        await world.source.execute(
            "DELETE FROM public.eppedugroupcache_t WHERE group_id=$1", int(world.group_b)
        )
        assert await _import_courses(world) == 1
    else:
        await world.source.execute("UPDATE public.epl_ind_plan_t SET archival_p=true WHERE id=200")
        assert await _import_courses(world) == 0
        assert (await client.get(url, params=params)).status_code == 403
        if intermediate == "empty_sync":
            with pytest.raises(ApiError, match="workload_not_found"):
                await _sync_teaching(world)

    if intermediate == "keep_one":
        await world.source.execute(
            "INSERT INTO public.eppedugroupcache_t VALUES (800,$1)", int(world.group_b)
        )
    else:
        await world.source.execute(
            "DELETE FROM public.eppedugroupcache_t WHERE group_id=$1", int(world.group_a)
        )
        await world.source.execute("UPDATE public.epl_ind_plan_t SET archival_p=false WHERE id=200")
    await world.source.execute("DELETE FROM public.ttevent_t WHERE id=1")
    assert await _import_courses(world) == (2 if intermediate == "keep_one" else 1)
    for path in (url, url + "/export"):
        for query in (params, params | {"offering_id": str(world.linked)}):
            response = await client.get(path, params=query)
            assert response.status_code == 503 and response.json()["code"] == "workload_outdated"
    with pytest.raises(ApiError, match="workload_period_conflict"):
        await _sync_teaching(world, start=date(2022, 9, 2))
    await _sync_teaching(world)
    assert (await client.get(url, params=params)).json()["totals"]["actual_hours"] == "1"


async def test_teaching_reassignment_during_import_and_journal(client, teaching_world, monkeypatch):
    """Разрешить запись занятия при чтении, исключить снятое назначение и отвергнуть старый импорт."""
    world = teaching_world
    monkeypatch.setitem(app.dependency_overrides, get_access_client, lambda: world.access)
    await _sync_teaching(world)
    url = f"/api/v1/journal/offerings/{world.linked}/lessons"
    lesson = {
        "date": date.today().isoformat(),
        "pair_number": 1,
        "lesson_type": "lecture",
        "extra": True,
        "comment": "Вне расписания",
        "homework": "Тест",
    }
    switched = False

    async def read_and_reassign(*args):
        nonlocal switched
        result = await read_teaching_workload(*args)
        if not switched:
            async with asyncio.timeout(5):
                assert (await client.post(url, json=lesson)).status_code == 201
            await world.source.execute("UPDATE public.epl_ind_plan_t SET archival_p=true WHERE id=200")
            assert await _import_courses(world) == 0
            assert (await client.post(url, json=lesson | {"pair_number": 2})).status_code == 403
            await world.source.execute("UPDATE public.epl_ind_plan_t SET archival_p=false WHERE id=200")
            assert await _import_courses(world) == 2
            switched = True
        return result

    try:
        monkeypatch.setattr("app.services.workload_sync.read_teaching_workload", read_and_reassign)
        with pytest.raises(ApiError, match="workload_offerings_changed"):
            await _sync_teaching(world)
        assert switched
        assert (
            await world.source.fetchval(
                "SELECT count(*) FROM education.lesson WHERE offering_id=$1", world.linked
            )
            == 1
        )
    finally:
        async with world.source.transaction():
            await world.source.execute("SET LOCAL lks.tandem_capture='off'")
            await world.source.execute("DELETE FROM education.lesson WHERE offering_id=$1", world.linked)


async def test_workload_real_permissions(client, teaching_world, monkeypatch):
    """Проверить штатные зависимости с серверной dev-политикой и точными ресурсными правами."""
    world = teaching_world
    url = "/api/v1/workload"
    params = {"teacher_id": str(world.teacher), "period_id": str(world.period)}
    await _sync_teaching(world)
    del client.headers["Authorization"]
    app.state.identity_provider = None
    teacher = world.teacher
    manager, admin, mixed, denied = uuid4(), uuid4(), uuid4(), uuid4()
    principals = [
        {"id": teacher, "login": "one", "roles": ["teacher"]},
        {"id": manager, "login": "two", "roles": ["methodist"], "managed_group_ids": [world.group_a]},
        {
            "id": admin,
            "login": "three",
            "roles": ["admin"],
            "managed_offering_ids": [world.primary, world.linked],
        },
        {
            "id": mixed,
            "login": "four",
            "roles": ["teacher", "methodist"],
            "managed_group_ids": [world.group_b],
        },
        {
            "id": denied,
            "login": "five",
            "roles": ["admin"],
            "managed_group_ids": [world.group_a, world.group_b],
        },
    ]
    tokens = {p["id"]: uuid4().hex for p in principals}
    grants = []
    for key in (teacher, manager, admin, mixed, denied):
        for resource, identifier in (
            ("offering", world.primary),
            ("group", world.group_a),
            ("offering", world.linked),
            ("group", world.group_b),
        ):
            grants.append(
                {
                    "user_id": key,
                    "resource": resource,
                    "resource_id": str(identifier) if key != denied else "*",
                    "actions": ["workload_read", "workload_export"],
                }
            )
        grants.append(
            {
                "user_id": key,
                "resource": "teacher",
                "resource_id": str(teacher),
                "actions": ["workload_pay_read"],
            }
        )
    policy = StubPolicy.model_validate(
        {
            "principals": principals,
            "token_hashes": {sha256(v.encode()).hexdigest(): k for k, v in tokens.items()},
            "grants": grants,
        }
    )
    stub = StubAccessProvider(policy)
    monkeypatch.setattr(app.state, "access_stub", stub, raising=False)
    app.state.access_client = AccessClient(stub)

    async def request(actor, path="", offering=None):
        query = params if offering is None else params | {"offering_id": str(offering)}
        return await client.get(
            url + path, params=query, headers={"Authorization": f"Bearer {tokens[actor]}"}
        )

    assert (await client.get(url, params=params)).status_code == 401
    assert (await request(teacher)).json()["rates"][0]["staff_rate"] == "0.5"
    for role in (teacher, admin):
        assert load_workbook(BytesIO((await request(role, "/export")).content)).sheetnames == [
            "Нагрузка",
            "Виды работ",
        ]
    for path in ("", "/export"):
        for actor in (manager, mixed, denied):
            assert (await request(actor, path)).status_code == 403
        assert (await request(mixed, path, world.primary)).status_code == 403
        assert (await request(manager, path, world.linked)).status_code == 403
        assert (await request(manager, path, world.primary)).status_code == 200
        assert (await request(mixed, path, world.linked)).status_code == 200
    data = (await request(admin)).json()
    assert "rates" not in data and "supplements" not in data and len(data["disciplines"]) == 2
    assert all("rate" not in item and "extras" not in item for item in data["breakdown"])
    scoped = (await request(manager, offering=world.primary)).json()
    assert "rates" not in scoped and "supplements" not in scoped and len(scoped["disciplines"]) == 1


@pytest.mark.parametrize("failure", ["group", "offering", "pay", "provider", "reassignment"])
async def test_workload_rechecks_export_before_delivery(client, teaching_world, failure):
    """Не вернуть файл после отзыва решения или смены назначений во время формирования."""
    world = teaching_world
    await _sync_teaching(world)
    decisions = {}

    async def access(_actor, resource, key, action):
        assert action == ("workload_pay_export" if resource == "teacher" else "workload_export")
        count = decisions.get((resource, key), 0) + 1
        decisions[resource, key] = count
        if count == 2:
            if failure == resource or (resource == "teacher" and failure == "pay"):
                return False
            if resource == "teacher" and failure == "provider":
                raise TimeoutError
            if resource == "teacher" and failure == "reassignment":
                await world.source.execute("UPDATE public.epl_ind_plan_t SET archival_p=true WHERE id=200")
                assert await _import_courses(world) == 0
        return True

    world.provider.has_access.side_effect = access
    params = {"teacher_id": str(world.teacher), "period_id": str(world.period)}
    response = await client.get("/api/v1/workload/export", params=params)
    assert response.status_code == (503 if failure == "provider" else 403)
    assert "content-disposition" not in response.headers


@pytest.mark.parametrize(
    "change, status", [("zone", 403), ("subject", 403), ("role", 403), ("unavailable", 503), ("expired", 401)]
)
async def test_workload_renew_identity_before_export(client, teaching_world, change, status):
    """Исключить выдачу XLSX при смене субъекта, полномочий или истечении токена."""
    world = teaching_world
    await _sync_teaching(world)
    groups = (world.group_a, world.group_b)
    actor = str(uuid4())
    initial = User(actor, "first", ("methodist",), managed_group_ids=groups)
    second = {
        "zone": User(actor, "first", ("methodist",), managed_group_ids=(world.group_a,)),
        "subject": User(str(uuid4()), "second", ("methodist",), managed_group_ids=groups),
        "role": User(actor, "first", ("student",), managed_group_ids=groups),
        "unavailable": TimeoutError(),
        "expired": ApiError(401, "unauthorized", "Токен недействителен"),
    }[change]
    identity = AsyncMock(authenticate=AsyncMock(side_effect=[initial, second]))
    app.state.identity_provider = identity
    params = {"teacher_id": str(world.teacher), "period_id": str(world.period)}
    result = await client.get("/api/v1/workload/export", params=params)
    assert result.status_code == status
    assert "content-disposition" not in result.headers
    assert identity.authenticate.await_count == 2
    assert identity.authenticate.await_args_list[0] == identity.authenticate.await_args_list[1]


@pytest.mark.parametrize("damaged", [False, True])
async def test_workload_previous_revision(teaching_world, damaged):
    """Перенести прежнюю локальную схему без удаления плана, факта или выдачи старого снимка."""
    world = teaching_world
    await _sync_teaching(world)
    async with world.sessions() as session:
        await (await session.connection()).run_sync(_migrate_items, "downgrade")
        plan = text("SELECT offering_id,details FROM app.workload_plan ORDER BY offering_id")
        facts = text("SELECT * FROM app.workload_fact ORDER BY offering_id,event_id")
        initial_plan = (await session.execute(plan)).all()
        initial_facts = (await session.execute(facts)).all()
        assert initial_plan and initial_facts
        for ddl in (
            "UPDATE public.alembic_version SET version_num='20261224_02'",
            "DROP INDEX app.ix_workload_period_teacher",
            "ALTER TABLE app.workload_plan DROP COLUMN binding_revision",
            "DROP TABLE app.discipline_offering, app.rpd_version, app.fos_version, app.student_roster_link",
            "DROP TABLE education.bell_catalog",
        ):
            await session.execute(text(ddl))
        connection = await session.connection()
        if damaged:
            await session.execute(text("ALTER TABLE app.workload_fact DROP CONSTRAINT ck_workload_hours"))
            with pytest.raises(ValueError):
                await connection.run_sync(upgrade_local)
            assert await session.scalar(text("SELECT to_regclass('app.discipline_offering') IS NULL"))
        else:
            await connection.run_sync(upgrade_local)
            assert await session.scalar(text("SELECT to_regclass('app.discipline_offering') IS NOT NULL"))
            assert await session.scalar(text("SELECT to_regclass('education.bell_catalog') IS NOT NULL"))
            assert await session.scalar(text("SELECT bool_and(binding_revision=0) FROM app.workload_plan"))
            with pytest.raises(ValueError):
                await connection.run_sync(upgrade_local)
        assert await session.scalar(text("SELECT version_num FROM public.alembic_version")) == (
            "20261224_02" if damaged else "20261224_workload"
        )
        assert (await session.execute(plan)).all() == initial_plan
        assert (await session.execute(facts)).all() == initial_facts
        await session.rollback()


def _migrate_items(connection, direction):
    with Operations.context(MigrationContext.configure(connection)):
        migration = import_module("migrations.versions.20261224_workload_items")
        getattr(migration, direction)()


async def test_workload_seed_and_migration(workload_world):
    """Проверить повтор демо-периода и перенос существующих часов в обе стороны."""
    async with workload_world.sessions() as session:
        await seed_workload.seed(session)
        await seed_workload.seed(session)
        ids = {"teacher": seed_workload.TEACHER}
        assert (
            await session.scalar(
                text("SELECT count(*) FROM app.workload_plan WHERE teacher_id=:teacher AND source='demo'"),
                ids,
            )
            == 1
        )
        assert (
            await session.scalar(
                text(
                    "SELECT sum(hours_fact) FROM app.workload_fact "
                    "WHERE teacher_id=:teacher AND source='manual'"
                ),
                ids,
            )
            == 2
        )
        await session.rollback()


async def test_workload_migrate_shared_plan(teaching_world):
    """Перенести план общего потока и сохранить исходные данные без повторов."""
    world = teaching_world
    await _sync_teaching(world)
    async with world.sessions() as session:
        connection = await session.connection()
        await connection.run_sync(_migrate_items, "downgrade")
        old = (
            await session.execute(
                text(
                    "SELECT offering_id,details-'fact_metadata',as_of "
                    "FROM app.workload_plan ORDER BY offering_id"
                )
            )
        ).all()
        assert len(old) == 2
        await connection.run_sync(_migrate_items, "upgrade")
        assert (
            old
            == (
                await session.execute(
                    text(
                        "SELECT offering_id,details,last_sync_at "
                        "FROM app.workload_snapshot ORDER BY offering_id"
                    )
                )
            ).all()
        )
        assert await session.scalar(text("SELECT count(*) FROM app.workload_plan")) == 2
        assert (
            await session.scalar(
                text(
                    "SELECT sum(hours_fact) FROM app.workload_fact "
                    "WHERE teacher_id=:teacher AND source='schedule'"
                ),
                {"teacher": world.teacher},
            )
            == 6
        )
        assert await session.scalar(text("SELECT max(cursor) FROM app.workload_snapshot")) == 2
        assert await session.scalar(text("SELECT bool_and(work_type='lecture') FROM app.workload_fact"))
        assert await session.scalar(
            text(
                "SELECT bool_and(rate=0.5 AND work_type<>'unspecified' AND extras<>'{}') "
                "FROM app.workload_plan"
            )
        )
        await session.rollback()


async def test_workload_calendar_detail_and_export(client, teaching_world):
    """Сверить контрольную неделю, детализацию, пустой период, суммы файла и ошибки доступа."""
    world = teaching_world
    url = "/api/v1/workload"
    window = {"from": "2022-09-01", "to": "2022-09-07"}
    assert (await client.get(url, params=window)).status_code == 503
    await _sync_teaching(world)
    data = (await client.get(url, params=window)).json()
    # Одно завершённое занятие по две академические единицы, ещё три вне основной версии.
    assert data["plan_coverage"] == "partial"
    assert data["totals"] == {"planned_hours": "25.25", "actual_hours": "2", "delta_hours": "-23.25"}
    detail = await client.get(url + "/detail", params=window | {"offering_id": str(world.primary)})
    assert detail.status_code == 200
    items = detail.json()["breakdown"]
    assert [(row["work_type"], row["hours_plan"], row["hours_fact"], row["delta"]) for row in items] == [
        ("lecture", "24", "2", "-22"),
        ("practice", "1.25", "0", "-1.25"),
    ]
    assert items[0]["rate"] == data["rates"] and items[0]["extras"] == data["supplements"]
    assert len(items[0]["extras"]) == 1
    assert (await client.get(url + "/detail", params=window)).status_code == 400
    for path in ("", "/detail", "/export"):
        denied = await client.get(
            url + path, params=window | {"teacher_id": str(uuid4()), "offering_id": str(world.primary)}
        )
        assert denied.status_code == 403 and "content-disposition" not in denied.headers
    file = await client.get(url + "/export", params=window | {"format": "xlsx"})
    assert file.status_code == 200
    assert f"workload_{world.teacher}_2022-09-01_2022-09-07.xlsx" in file.headers["content-disposition"]
    book = load_workbook(BytesIO(file.content))
    assert "полных периодов" in book.active["C3"].value
    assert list(book.active.values)[-1][2:] == tuple(map(float, data["totals"].values()))
    assert [row[4:] for row in list(book["Виды работ"].values)[1:]] == [(24, 2, -22), (1.25, 0, -1.25)] * 2
    full = (await client.get(url, params=window | {"to": "2022-12-31"})).json()
    assert full["plan_coverage"] == "full" and full["totals"]["actual_hours"] == "3"
    empty = {"from": "2023-01-01", "to": "2023-01-07"}
    result = await client.get(url, params=empty)
    assert result.status_code == 200
    assert result.json()["plan_coverage"] == "empty"
    assert result.json()["disciplines"] == result.json()["breakdown"] == []
    assert set(result.json()["totals"].values()) == {"0"}
    export = await client.get(url + "/export", params=empty)
    assert list(load_workbook(BytesIO(export.content)).active.values)[-1][2:] == (0, 0, 0)
    await world.source.execute("DELETE FROM app.workload_plan WHERE teacher_id=$1", world.teacher)
    for path in (url, url + "/export"):
        assert (await client.get(path, params=window)).status_code == 503
    await _sync_teaching(world)
    await world.source.execute("DELETE FROM app.workload_snapshot WHERE offering_id=$1", world.primary)
    assert (await client.get(url, params=empty)).status_code == 503


async def test_workload_substitute_without_plan(client, teaching_world):
    """Учесть фактическую замену без собственной строки плана только при активной привязке."""
    world = teaching_world
    url = "/api/v1/workload"
    window = {"from": "2022-09-05", "to": "2022-09-11"}
    await world.source.execute("""
        DELETE FROM public.epl_time_item_edu_load_t WHERE id IN (1,2);
        UPDATE public.ttevent2pps_t SET pps_id=1 WHERE event_id=6;
    """)
    await _sync_teaching(world)
    response = (await client.get(url, params=window)).json()
    assert response["totals"] == {"planned_hours": "0", "actual_hours": "2", "delta_hours": "2"}
    assert response["rates"] == response["supplements"] == []
    # Для отчёта об исполнении индивидуального плана такая связь остаётся неподтверждённой.
    report = await client.post("/api/v1/reports/export", json=_report_request(world.primary))
    assert report.status_code == 503
    await world.source.execute("UPDATE public.ttevent2pps_t SET pps_id=2 WHERE event_id=6")
    await _sync_teaching(world)
    assert (await client.get(url, params=window)).json()["totals"]["actual_hours"] == "0"
    assert await _import_courses(world) == 0
    assert (await client.get(url, params=window)).status_code == 403


async def test_workload_source_outage(client, teaching_world):
    """Проверить метрики и сохранность опубликованного плана при отказе источника."""
    world = teaching_world
    events = await _cli(world)
    sql = """SELECT id, external_id, hours_plan, work_type, rate, extras, discipline_offering_id
             FROM app.workload_plan WHERE teacher_id=$1 ORDER BY external_id"""
    original = await world.source.fetch(sql, world.teacher)
    assert [row["work_type"] for row in original] == ["lecture", "practice"]
    assert all(row["discipline_offering_id"] is None and row["rate"] == 0.5 for row in original)
    assert len(json.loads(original[0]["extras"])) == 4
    await world.source.execute("UPDATE public.epl_time_item_edu_load_t SET timeamountaslong_p=100 WHERE id=1")
    events += await _cli(world)
    current = await world.source.fetch(sql, world.teacher)
    assert [row["id"] for row in current] == [row["id"] for row in original]
    assert current[0]["hours_plan"] == 1
    url = "/api/v1/workload"
    params = {"period_id": str(world.period)}
    published = (await client.get(url, params=params)).json()
    await world.source.execute("ALTER TABLE public.epl_time_item_edu_load_t RENAME TO unavailable_plan")
    try:
        events += await _cli(world, expected=1)
        assert (await client.get(url, params=params)).json() == published
        assert await world.source.fetch(sql, world.teacher) == current
    finally:
        await world.source.execute("ALTER TABLE public.unavailable_plan RENAME TO epl_time_item_edu_load_t")
    success = [event for event in events if event["event"] == "workload_sync_completed"]
    assert len(success) == 2 and success[-1]["fact_recalculated"] == 2
    assert datetime.fromisoformat(success[-1]["last_sync_at"]) == datetime.fromisoformat(published["as_of"])
    assert events[-1]["event"] == "workload_sync_failed" and events[-1]["stage"] == "source"
    assert all(record["duration_ms"] >= 0 for record in (*success, events[-1]))
    assert all(key not in str(events) for key in (str(world.teacher), "1000.75", "amount_rub"))


async def test_workload_full_type_code(client, teaching_world):
    """Сохранить код максимальной длины в плане, факте и файле без формулы Excel."""
    world = teaching_world
    code = "=\x07" + "П" * 253
    await world.source.execute("UPDATE public.epp_group_type_t SET code_p=$1 WHERE id=1", code)
    await _sync_teaching(world)
    for sql in (
        "SELECT work_type FROM app.workload_plan WHERE teacher_id=$1 AND external_id='1'",
        "SELECT work_type FROM app.workload_fact WHERE teacher_id=$1 AND event_id='1'",
    ):
        assert await world.source.fetchval(sql, world.teacher) == code
    params = {"period_id": str(world.period)}
    response = await client.get("/api/v1/workload/export", params=params)
    cell = load_workbook(BytesIO(response.content))["Виды работ"]["B2"]
    assert cell.data_type == "s" and cell.value == code.replace("\x07", "�")


async def test_workload_teacher_transfer(client, teaching_world, monkeypatch):
    """Перенести одно занятие по фактическому преподавателю без изменения двух планов."""
    world = teaching_world
    source = world.source
    second = UUID(await source.fetchval("SELECT guid_p FROM public.personrole_t WHERE id=2"))
    # В синтетическом источнике проверяем несколько последовательных пересчётов без ожидания квоты.
    monkeypatch.setattr("app.source.tandem.client._requests", deque(maxlen=1))
    await source.execute("""
        UPDATE public.epl_pl_pps_t SET workperiodrateaslong_p=10000 WHERE id=301;
        UPDATE public.epl_time_item_edu_load_t SET timeamountaslong_p=600 WHERE id=3;
    """)

    async def load_second():
        async with world.sessions.begin() as session:
            return await sync_courses(session, TandemCourseSource(world.upstream), second, world.period)

    async def refresh(teacher):
        async with world.sessions() as session:
            await sync_workload(
                session, world.upstream, teacher, world.period, date(2022, 9, 1), date(2022, 12, 31)
            )

    async def check(teacher, planned, actual):
        app.state.identity_provider.authenticate.return_value = User(str(teacher), "teacher", ("teacher",))
        url = "/api/v1/workload"
        params = {"period_id": str(world.period)}
        result = await client.get(url, params=params)
        assert result.status_code == 200
        expected = (planned, actual, actual - planned)
        assert tuple(map(float, result.json()["totals"].values())) == expected
        file = await client.get(url + "/export", params=params)
        assert list(load_workbook(BytesIO(file.content)).active.values)[-1][2:] == expected

    try:
        assert await load_second() == 2
        for old, new in ((3, 2), (1, 4), (1, 4), (1, 2)):
            if new == 4:
                await source.execute("UPDATE public.ttevent2pps_t SET pps_id=2 WHERE event_id=1")
            elif old == 1:
                await source.execute("DELETE FROM public.ttevent_t WHERE id=1")
            await refresh(world.teacher)
            await refresh(second)
            await check(world.teacher, 25.25, old)
            await check(second, 6, new)
        await source.execute("UPDATE public.epl_ind_plan_t SET archival_p=true WHERE id=201")
        assert await load_second() == 0
        with pytest.raises(ApiError, match="workload_not_found"):
            await refresh(second)
        params = {"period_id": str(world.period)}
        assert (await client.get("/api/v1/workload", params=params)).status_code == 403
        await source.execute("UPDATE public.epl_ind_plan_t SET archival_p=false WHERE id=201")
        assert await load_second() == 2
        assert (await client.get("/api/v1/workload", params=params)).status_code == 503
        await refresh(second)
        await check(second, 6, 2)
    finally:
        async with source.transaction():
            await source.execute("SET LOCAL lks.tandem_capture='off'")
            await source.execute("DELETE FROM app.workload_snapshot WHERE teacher_id=$1", second)
            await source.execute("DELETE FROM app.workload_plan WHERE teacher_id=$1", second)
            await source.execute(
                """
                DELETE FROM app.discipline_offering WHERE offering_id IN
                (SELECT id FROM education.offering WHERE teacher_id=$1)
            """,
                second,
            )
            await source.execute(
                "DELETE FROM education.offering WHERE teacher_id=$1 AND id<>$2", second, world.foreign
            )


async def test_workload_multiple_periods(client, teaching_world):
    """Проверить допуск до отбора дат и сохранить все изменения ставок и выплат между периодами."""
    world = teaching_world
    await _sync_teaching(world)
    second, period = uuid4(), uuid4()
    url = "/api/v1/workload"
    window = {"from": "2022-09-01", "to": "2023-05-31"}
    async with world.source.transaction():
        await world.source.execute("SET LOCAL lks.tandem_capture='off'")
        await world.source.execute("INSERT INTO public.epp_year_part_t VALUES(10,12,$1,13)", str(period))
        await world.source.execute(
            """
            INSERT INTO education.offering(id,teacher_id,period_id,curriculum_unit_id,group_id)
            VALUES ($1,$2,$3,$4,$5)
        """,
            second,
            world.teacher,
            period,
            world.discipline,
            world.group_a,
        )
        await world.source.execute(
            """
            INSERT INTO app.discipline_offering(offering_id,registry_id,part_id,title,active)
            SELECT $1,registry_id,part_id,title,true FROM app.discipline_offering WHERE offering_id=$2
        """,
            second,
            world.primary,
        )
    try:
        for path in (url, url + "/export"):
            assert (await client.get(path, params=window)).status_code == 503
        world.provider.has_access.side_effect = lambda actor, resource, key, action: key != str(second)
        for path in (url, url + "/export"):
            assert (await client.get(path, params=window)).status_code == 403
        world.provider.has_access.side_effect = None
        await world.source.execute("""
            UPDATE public.epl_pl_pps_t SET staffrateaslong_p=7500 WHERE id=300;
            UPDATE public.employeepayment_t SET paymentvalue_p=10 WHERE id=2;
        """)
        async with world.sessions() as session:
            await sync_workload(
                session, world.upstream, world.teacher, period, date(2023, 1, 1), date(2023, 5, 31)
            )
        data = (await client.get(url, params=window)).json()
        assert data["totals"]["planned_hours"] == "9025.25" and data["period_id"] is None
        assert [(rate["period_id"], rate["staff_rate"]) for rate in data["rates"]] == [
            (str(world.period), "0.5"),
            (str(period), "0.75"),
        ]
        assert [entry["value"] for entry in data["supplements"] if entry["unit"] == "base_percent"] == [
            "5",
            "10",
        ]
        assert {row["rate"][0]["staff_rate"] for row in data["breakdown"]} == {"0.5", "0.75"}
        file = await client.get(url + "/export", params=window)
        book = load_workbook(BytesIO(file.content))
        assert list(book["Ставки"].values)[1:] == [(0.5, 1, str(world.period)), (0.75, 1, str(period))]
        assert [row[4] for row in book["Доплаты"].values if row[5] == "% от базового оклада"] == [5, 10]
        world.provider.has_access.side_effect = lambda actor, resource, key, action: key != str(second)
        first_only = window | {"to": "2022-12-31"}
        assert (await client.get(url, params=first_only)).status_code == 200
        assert (await client.get(url, params=window)).status_code == 403
    finally:
        async with world.source.transaction():
            await world.source.execute("SET LOCAL lks.tandem_capture='off'")
            await world.source.execute("DELETE FROM app.discipline_offering WHERE offering_id=$1", second)
            await world.source.execute("DELETE FROM app.workload_snapshot WHERE offering_id=$1", second)
            await world.source.execute("DELETE FROM education.offering WHERE id=$1", second)
