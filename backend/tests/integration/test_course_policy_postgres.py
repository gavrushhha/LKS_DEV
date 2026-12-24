"""Проверка P01–P04 через штатные зависимости identity, AccessClient и PostgreSQL."""

import asyncio
from hashlib import sha256
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from test_courses_postgres import SyntheticBucket, _group, _offering, wait_for_update
from test_courses_postgres import sessions as sessions
from test_courses_postgres import target as target

from app.core.config import settings
from app.core.deps import User, get_current_user
from app.integrations.access import AccessClient
from app.integrations.access_stub import StubAccessProvider, StubPolicy
from app.integrations.course_files import CourseFiles
from app.main import app, lifespan
from app.models.courses import DisciplineOffering, RpdVersion
from app.models.journal import JournalStudent, Offering, Statement
from app.services.course_sync import sync_courses
from app.source.tandem.courses import Assignment

pytestmark = pytest.mark.integration
BASE = "/api/v1/courses"
ACTIONS = (
    "course_list",
    "rpd_history",
    "rpd_download",
    "rpd_upload",
    "fos_history",
    "fos_download",
    "fos_upload",
)


@pytest.fixture
async def course(sessions, monkeypatch):
    """Создать активное назначение преподавателя и подменить только клиент корзины."""
    monkeypatch.setattr(settings, "app_env", "dev")
    teacher, period, group, registry = uuid4(), uuid4(), _group(), uuid4()
    offering = await _offering(sessions, teacher, period, group, registry)
    source = AsyncMock()
    source.read.return_value = [
        Assignment(plan_id=1, registry_id=registry, part_id=uuid4(), group_id=int(group), title="Курс")
    ]
    async with sessions.begin() as session:
        await sync_courses(session, source, teacher, period)
    bucket = SyntheticBucket()
    app.state.course_files = CourseFiles(bucket, "closed")
    return teacher, period, group, offering, bucket


def _identity(actor, roles, groups, offerings, *, actions=ACTIONS, **area):
    token = uuid4().hex
    policy = StubPolicy.model_validate(
        {
            "principals": [{"id": actor, "roles": roles, "login": "synthetic", **area}],
            "token_hashes": {sha256(token.encode()).hexdigest(): actor},
            "grants": [
                {"user_id": actor, "resource": resource, "resource_id": str(value), "actions": actions}
                for resource, identifiers in (("group", groups), ("offering", offerings))
                for value in identifiers
            ],
        }
    )
    app.state.access_stub = StubAccessProvider(policy)
    app.state.access_client = AccessClient(app.state.access_stub)
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/pdf"}


async def test_courses_only_policy(course, client, monkeypatch, tmp_path, target, synthetic_pdf):
    """Изолировать разрешения дисциплин и отклонить смену политики при выдаче."""
    from pydantic import SecretStr

    teacher, _, group, offering, bucket = course
    path = tmp_path / "policy.json"
    headers = _identity(teacher, ("teacher",), [group], [offering])
    path.write_text(app.state.access_stub.policy.model_dump_json(), encoding="utf-8")
    monkeypatch.setattr(settings, "courses_access_stub_policy_file", str(path))
    monkeypatch.setattr(settings, "access_stub_policy_file", "")
    monkeypatch.setattr(settings, "lks_db_dsn", SecretStr(target.render_as_string(hide_password=False)))
    monkeypatch.setattr("app.main.monitor_outboxes", AsyncMock())
    monkeypatch.setattr(settings, "courses_s3_bucket", "")
    monkeypatch.setattr(settings, "statement_s3_bucket", "")
    monkeypatch.setattr(settings, "student_roster_sync_enabled", False)
    async with lifespan(app):
        assert app.state.access_stub is None
        app.state.course_files = CourseFiles(bucket, "closed")
        assert (await client.get(BASE, headers={"Authorization": "Bearer invalid"})).status_code == 401
        result = await client.get(BASE, headers=headers)
        assert [row["offering_id"] for row in result.json()] == [str(offering)]
        resource = f"{BASE}/{offering}/rpd"
        assert (await client.post(resource, headers=headers, content=synthetic_pdf)).status_code == 201
        assert (await client.get(resource, headers=headers)).content == synthetic_pdf
        other = "/api/v1/schedule?date_from=2026-01-01&date_to=2026-01-01"
        assert (await client.get(other, headers={"Authorization": "Bearer invalid"})).status_code == 400
        assert (await client.get(other, headers=headers)).status_code == 400
        original = bucket.get_object

        def _revoke(**kwargs):
            path.write_text('{"principals":[],"token_hashes":{}}', encoding="utf-8")
            return original(**kwargs)

        monkeypatch.setattr(bucket, "get_object", _revoke)
        result = await client.get(resource, headers=headers)
        assert result.status_code == 403 and synthetic_pdf not in result.content
        assert (await client.get(BASE, headers=headers)).status_code == 401
        path.write_text("{", encoding="utf-8")
        assert (await client.get(BASE, headers=headers)).status_code == 503
        path.unlink()
        assert (await client.get(BASE, headers=headers)).status_code == 503


async def test_external_identity_conflict(course, client, monkeypatch, tmp_path):
    """Исключить подмену личности при уже подключённом провайдере."""
    teacher, _, group, offering, _ = course
    path = tmp_path / "policy.json"
    headers = _identity(teacher, ("teacher",), [group], [offering])
    path.write_text(app.state.access_stub.policy.model_dump_json(), encoding="utf-8")
    monkeypatch.setattr(settings, "courses_access_stub_policy_file", str(path))
    assert (await client.get(BASE, headers=headers)).status_code == 503
    app.state.access_stub = None
    app.state.identity_provider = AsyncMock()
    app.state.identity_provider.authenticate.return_value = User(str(teacher), "synthetic", ("teacher",))
    assert (await client.get(BASE, headers=headers)).status_code == 503


@pytest.mark.parametrize("kind", ["rpd", "fos"])
async def test_course_matrix(course, sessions, client, synthetic_pdf, kind):
    """Проверить границы каждой роли со штатными зависимостями и точными разрешениями."""
    teacher, period, group, offering, bucket = course
    path = f"{BASE}/{offering}/{kind}"
    headers = _identity(teacher, ("teacher",), [group], [offering])
    assert (await client.get(path, headers=headers)).status_code == 404
    assert (await client.post(path, content=synthetic_pdf, headers=headers)).status_code == 201
    student = uuid4()
    async with sessions.begin() as session:
        session.add(JournalStudent(id=student, group_id=group, name="Тест"))
    for actor, roles, area, listed, read, write in [
        (teacher, ("teacher",), {}, True, True, True),
        (uuid4(), ("teacher",), {}, False, False, False),
        (student, ("student",), {}, True, False, False),
        (student, ("student", "curator"), {}, True, False, False),
        (student, ("student", "teacher"), {}, True, False, False),
        (uuid4(), ("admin",), {}, False, False, False),
        (uuid4(), ("methodist",), {}, False, False, False),
        (uuid4(), ("methodist",), {"managed_group_ids": [group]}, True, True, True),
        (uuid4(), ("admin",), {"managed_offering_ids": [offering]}, True, True, False),
        (uuid4(), ("teacher", "admin"), {"managed_group_ids": [group]}, True, True, False),
        (teacher, ("admin", "teacher"), {}, True, True, True),
    ]:
        headers = _identity(actor, roles, [group], [offering], **area)
        result = await client.get(BASE, headers=headers)
        assert result.status_code == 200
        assert [row["offering_id"] for row in result.json()] == ([str(offering)] if listed else [])
        if listed:
            assert set(result.json()[0]) == {
                "offering_id",
                "teacher_id",
                "period_id",
                "group_id",
                "curriculum_unit_id",
                "title",
            }
        before = len(bucket.objects)
        for endpoint in (path, path + "?version=1", path + "/versions"):
            response = await client.get(endpoint, headers=headers)
            assert response.status_code == (200 if read else 403)
            if not read:
                assert (
                    response.json()["code"] == "insufficient_scope" and synthetic_pdf not in response.content
                )
            elif endpoint.endswith("versions"):
                assert "created_by" not in response.json()[0]
            else:
                assert response.content == synthetic_pdf
        upload = await client.post(path, content=synthetic_pdf, headers=headers)
        assert upload.status_code == (201 if write else 403)
        assert len(bucket.objects) == before + int(write)


@pytest.mark.parametrize(
    "role", ["curator", "parent", "deanery", "operator", "program_head", "department_staff"]
)
async def test_unrelated_roles(course, client, role):
    """Исключить доступ по группе или зоне управления без подходящей роли."""
    teacher, _, group, offering, _ = course
    headers = _identity(teacher, (role,), [group], [offering], group_ids=[group], managed_group_ids=[group])
    for path in (BASE, f"{BASE}/{offering}/rpd", f"{BASE}/{offering}/fos/versions"):
        assert (await client.get(path, headers=headers)).status_code == 403


async def test_exact_grants_and_anonymous_targets(course, client, synthetic_pdf):
    """Исключить звёздочку, перенос разрешения между действиями и раскрытие существования."""
    teacher, _, group, offering, bucket = course
    path = f"{BASE}/{offering}/rpd"
    for groups, offerings in [(["*"], [offering]), ([group], ["*"]), ([], [offering]), ([group], [])]:
        headers = _identity(teacher, ("teacher",), groups, offerings)
        assert (await client.get(BASE, headers=headers)).json() == []
        assert (await client.get(path, headers=headers)).status_code == 403
        assert (await client.post(path, headers=headers, content=synthetic_pdf)).status_code == 403
    assert not bucket.objects
    headers = _identity(teacher, ("teacher",), [group], [offering], actions=["read", "write", "rpd_history"])
    assert (await client.get(BASE, headers=headers)).json() == []
    assert (await client.get(path + "/versions", headers=headers)).status_code == 200
    for route in (path, path + "?version=3", f"{BASE}/{offering}/fos/versions", f"{BASE}/{uuid4()}/rpd"):
        denied = await client.get(route, headers=headers)
        assert denied.status_code == 403 and denied.json()["code"] == "insufficient_scope"
    assert (await client.post(path, headers=headers, content=synthetic_pdf)).status_code == 403
    assert not bucket.objects


async def test_student_moves_before_page(course, sessions, client):
    """Не раскрывать дисциплину прежней группы даже при переводе во время проверки Access."""
    _, period, group, offering, _ = course
    student, other = uuid4(), _group()
    foreign = await _offering(sessions, uuid4(), period, other, uuid4())
    async with sessions.begin() as session:
        session.add(
            DisciplineOffering(
                offering_id=foreign, registry_id=uuid4(), part_id=uuid4(), title="Чужой", active=True
            )
        )
        session.add(JournalStudent(id=student, group_id=group, name="Тест"))
    headers = _identity(
        student, ("student", "curator"), [group, other], [offering, foreign], group_ids=[other]
    )
    assert [r["offering_id"] for r in (await client.get(BASE, headers=headers)).json()] == [str(offering)]

    async def move(*args):
        async with sessions.begin() as session:
            (await session.get(JournalStudent, student)).group_id = other
        return True

    redis = AsyncMock()
    redis.get.return_value = "true"
    app.state.access_client = AccessClient(AsyncMock(has_access=AsyncMock(side_effect=move)), redis)
    assert (await client.get(BASE, headers=headers)).json() == []
    redis.get.assert_not_awaited()
    app.state.access_client = AccessClient(app.state.access_stub)
    assert [r["offering_id"] for r in (await client.get(BASE, headers=headers)).json()] == [str(foreign)]


async def test_filtered_page_and_point_query(course, sessions, client):
    """Проверять разрешения до пагинации и только запрошенную дисциплину для файла."""
    teacher, period, group, offering, _ = course
    ids = [offering]
    async with sessions.begin() as session:
        for active in (True, True, False, None):
            row = Offering(teacher_id=teacher, period_id=period, group_id=group, curriculum_unit_id=uuid4())
            session.add(row)
            await session.flush()
            if active is not None:
                session.add(
                    DisciplineOffering(
                        offering_id=row.id,
                        registry_id=row.curriculum_unit_id,
                        part_id=uuid4(),
                        title="Курс",
                        active=active,
                    )
                )
            if active:
                ids.append(row.id)
    ids.sort()
    headers = _identity(teacher, ("teacher",), [group], ids[1:])
    for offset in (0, 1):
        response = await client.get(
            BASE, params={"limit": 1, "offset": offset, "period_id": str(period)}, headers=headers
        )
        assert [r["offering_id"] for r in response.json()] == [str(ids[offset + 1])]
    assert (await client.get(BASE, params={"teacher_id": str(uuid4())}, headers=headers)).json() == []
    provider = AsyncMock(has_access=AsyncMock(return_value=True))
    app.state.access_client = AccessClient(provider)
    response = await client.get(f"{BASE}/{offering}/rpd/versions", headers=headers)
    assert response.status_code == 200 and provider.has_access.await_count == 2
    result = await client.get(BASE, headers=headers)
    assert [r["offering_id"] for r in result.json()] == list(map(str, ids))


@pytest.mark.parametrize("status", ["formed", "signed", "closed", "unknown"])
async def test_statement_blocks_publication(course, sessions, client, synthetic_pdf, status):
    """Проверить ограничения периода до помещения файла в корзину."""
    teacher, period, group, offering, bucket = course
    headers = _identity(teacher, ("teacher",), [group], [offering])
    async with sessions.begin() as session:
        session.add(Statement(offering_id=offering, period_id=period, version=1, status=status, rows=[]))
    path = f"{BASE}/{offering}/rpd"
    response = await client.post(path, headers=headers, content=synthetic_pdf)
    assert response.status_code == (503 if status == "unknown" else 409)
    assert not bucket.objects
    assert (await client.get(path + "/versions", headers=headers)).status_code == 200


async def test_fail_closed_and_fresh(course, client, synthetic_pdf, monkeypatch):
    """Исключить положительный кэш после отзыва и публикацию без повторного разрешения."""
    teacher, _, group, offering, bucket = course
    path = f"{BASE}/{offering}/rpd"
    headers = _identity(teacher, ("teacher",), [group], [offering])
    assert (await client.post(path, headers=headers, content=synthetic_pdf)).status_code == 201
    redis = AsyncMock()
    redis.get.return_value = "true"
    # Отзываем решение по группе на втором чтении, затем на публикации под блокировкой.
    provider = AsyncMock(has_access=AsyncMock(side_effect=[True, True, False]))
    app.state.access_client = AccessClient(provider, redis)
    denied = await client.get(path, headers=headers)
    assert denied.status_code == 403 and synthetic_pdf not in denied.content
    provider.has_access.side_effect = [True, True, True, True, False]
    denied = await client.post(path, headers=headers, content=synthetic_pdf)
    assert denied.status_code == 403 and len(bucket.objects) == 2
    redis.get.assert_not_awaited()
    app.state.access_client = AccessClient(app.state.access_stub)
    history = (await client.get(path + "/versions", headers=headers)).json()
    assert [v["version"] for v in history] == [1]
    app.state.access_client = AccessClient(AsyncMock(has_access=AsyncMock(side_effect=TimeoutError)))
    unavailable = await client.get(path, headers=headers)
    assert unavailable.status_code == 503 and unavailable.json()["code"] == "access_unavailable"
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User("dev", "dev", ("methodist",))
    )
    invalid = await client.get(BASE)
    assert invalid.status_code == 503 and invalid.json()["code"] == "authentication_unavailable"


@pytest.mark.parametrize("commit", [True, False], ids=["withdraw", "rollback"])
async def test_publish_waits_for_import(course, sessions, client, synthetic_pdf, commit):
    """Проверить публикацию после фиксации или отката отзыва назначения."""
    teacher, period, group, offering, bucket = course
    headers = _identity(teacher, ("teacher",), [group], [offering])
    path = f"{BASE}/{offering}/rpd"
    source = AsyncMock()
    source.read.return_value = []
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        async with sessions.begin() as importer:
            await sync_courses(importer, source, teacher, period)
            pid = await importer.scalar(text("SELECT pg_backend_pid()"))
            request = tasks.create_task(client.post(path, headers=headers, content=synthetic_pdf))
            await wait_for_update(sessions, pid, request)
            if not commit:
                await importer.rollback()
    assert request.result().status_code == (403 if commit else 201)
    assert len(bucket.objects) == 1
    async with sessions() as session:
        assert (await session.get(DisciplineOffering, offering)).active is not commit
        versions = list(
            await session.scalars(select(RpdVersion.version).where(RpdVersion.offering_id == offering))
        )
        assert versions == ([] if commit else [1])
    if commit:
        assert (await client.get(BASE, headers=headers)).json() == []
        assert (await client.get(path, headers=headers)).status_code == 403
        assert (await client.get(path + "/versions", headers=headers)).status_code == 403
        assert (await client.post(path, headers=headers, content=synthetic_pdf)).status_code == 403
        assert len(bucket.objects) == 1


async def test_assignment_withdrawn_during_download(course, sessions, client, synthetic_pdf):
    """Не выдать уже полученный PDF при снятии в ходе последнего решения Access."""
    teacher, period, group, offering, _ = course
    headers = _identity(teacher, ("teacher",), [group], [offering])
    path = f"{BASE}/{offering}/rpd"
    assert (await client.post(path, headers=headers, content=synthetic_pdf)).status_code == 201
    source = AsyncMock()
    source.read.return_value = []

    async def withdraw(*args):
        if provider.has_access.await_count == 4:
            async with sessions.begin() as session:
                await sync_courses(session, source, teacher, period)
        return True

    provider = AsyncMock(has_access=AsyncMock(side_effect=withdraw))
    app.state.access_client = AccessClient(provider)
    result = await client.get(path + "?version=1", headers=headers)
    assert result.status_code == 403 and synthetic_pdf not in result.content
    assert "content-disposition" not in result.headers


async def test_statement_closed_while_waiting(course, sessions, client, synthetic_pdf):
    """Не публиковать новую версию при закрытии ведомости в конкурирующей транзакции."""
    teacher, period, group, offering, bucket = course
    headers = _identity(teacher, ("teacher",), [group], [offering])
    path = f"{BASE}/{offering}/fos"
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        async with sessions.begin() as writer:
            await writer.scalar(select(Offering.id).where(Offering.id == offering).with_for_update())
            writer.add(Statement(offering_id=offering, period_id=period, version=1, status="closed", rows=[]))
            await writer.flush()
            pid = await writer.scalar(text("SELECT pg_backend_pid()"))
            request = tasks.create_task(client.post(path, headers=headers, content=synthetic_pdf))
            await wait_for_update(sessions, pid, request)
    assert request.result().status_code == 409
    assert len(bucket.objects) == 1
    assert (await client.get(path + "/versions", headers=headers)).json() == []
