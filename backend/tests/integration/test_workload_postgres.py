"""Сквозная проверка отчёта нагрузки на выделенной синтетической PostgreSQL."""

import asyncio
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import asyncpg
import pytest
from openpyxl import load_workbook
from pydantic import SecretStr
from pypdf import PdfReader
from sqlalchemy import delete, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import Settings, settings
from app.core.deps import User, get_current_user
from app.core.report_deps import build_workload_adapter, get_report_data_service
from app.integrations.access import AccessClient
from app.integrations.statement_files import LocalStatementFiles
from app.main import app
from app.models.journal import Offering
from app.models.report_job import ReportJob
from app.models.report_schedule import ReportSchedule
from app.models.schedule_dictionary import ScheduleGroup
from app.repositories.report_jobs import ReportJobRepository
from app.services.report_jobs import ReportJobWorker
from app.source.tandem.client import TandemClient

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
