"""Проверка API создания работ и истории версий."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from redis.exceptions import RedisError
from sqlalchemy import create_engine, event, update
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.v1 import theses
from app.core.access_deps import get_access_client
from app.core.deps import User, get_current_user
from app.core.errors import ApiError, register_exception_handlers
from app.core.lks_db import get_lks_session
from app.core.thesis_cursors import ThesisCursors
from app.models.journal import AuditRecord
from app.models.outbox import OutboxEvent
from app.models.thesis import ThesisReview, ThesisVersion, ThesisWork


class AsyncSessionAdapter:
    """Выполнить SQLAlchemy-запросы теста в изолированной SQLite."""

    def __init__(self, session):
        self.session = session

    def add(self, obj):
        self.session.add(obj)

    def add_all(self, objects):
        self.session.add_all(objects)

    async def scalar(self, query):
        return self.session.scalar(query)

    async def scalars(self, query):
        return self.session.scalars(query)

    async def flush(self):
        self.session.flush()

    async def commit(self):
        self.session.commit()


class Access:
    """Подтвердить только серверные разрешения владельца."""

    def __init__(self, owner):
        self.owner = str(owner)

    async def has_access(self, user_id, resource, resource_id, action):
        return user_id == self.owner


@pytest.mark.asyncio
async def test_thesis_flow_and_access(monkeypatch):
    """Проверить создание, историю, блокировку допуска и чужой доступ."""
    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        execution_options={"schema_translate_map": {"app": None, "education": None}},
    )
    event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
    for table in (
        ThesisWork.__table__,
        ThesisVersion.__table__,
        ThesisReview.__table__,
        AuditRecord.__table__,
        OutboxEvent.__table__,
    ):
        table.create(engine)
    session = Session(engine, expire_on_commit=False)
    owner, student, supervisor = uuid4(), uuid4(), uuid4()
    user = User(id=str(owner), login="owner", roles=("student",))
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(theses.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_access_client] = lambda: Access(owner)
    app.dependency_overrides[get_lks_session] = lambda: AsyncSessionAdapter(session)
    monkeypatch.setattr(
        theses, "_sign", lambda method, file_id: f"https://storage.example/{method}/{file_id}"
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/theses",
            json={"type": "course", "student_id": str(student), "supervisor_id": str(supervisor)},
        )
        assert response.status_code == 201
        work_id = response.json()["id"]
        url = f"/api/v1/theses/{work_id}/versions"
        first = await client.post(url)
        second = await client.post(url)
        assert first.status_code == second.status_code == 201
        assert first.json()["version"]["n"] == 1
        assert second.json()["version"]["n"] == 2
        assert first.json()["headers"] == {"If-None-Match": "*"}
        assert first.json()["version"]["file_id"] != second.json()["version"]["file_id"]
        assert (await client.get(url)).json() == []
        version_id = first.json()["version"]["id"]
        retry = await client.post(f"{url}/{version_id}/upload-url")
        assert retry.status_code == 200
        assert retry.json()["version"]["id"] == version_id
        assert (await client.get(f"{url}/{version_id}/download")).status_code == 404

        def missing(_file_id):
            raise ApiError(409, "thesis_file_missing", "Файл ещё не загружен")

        monkeypatch.setattr(theses, "_confirm_object", missing)
        assert (await client.post(f"{url}/{version_id}/confirm")).status_code == 409
        assert (await client.get(url)).json() == []
        monkeypatch.setattr(theses, "_confirm_object", lambda _: None)
        assert (await client.post(f"{url}/{version_id}/confirm")).status_code == 200
        assert (await client.post(f"{url}/{version_id}/upload-url")).status_code == 409
        second_id = second.json()["version"]["id"]
        assert (await client.post(f"{url}/{second_id}/confirm")).status_code == 200
        assert len((await client.get(url)).json()) == 2
        assert (await client.get(f"{url}/{version_id}/download")).status_code == 200
        reviewer = User(id=str(uuid4()), login="reviewer", roles=("reviewer",))
        app.dependency_overrides[get_current_user] = lambda: reviewer
        assert (await client.get(url)).status_code == 403
        app.dependency_overrides[get_access_client] = lambda: Access(UUID(reviewer.id))
        assert (await client.get(url)).status_code == 200
        assert (await client.get(f"{url}/{version_id}/download")).status_code == 200
        assert (await client.post(url)).status_code == 403
        app.dependency_overrides[get_access_client] = lambda: Access(owner)
        app.dependency_overrides[get_current_user] = lambda: User(
            id=str(uuid4()), login="other", roles=("student",)
        )
        assert (await client.get(url)).status_code == 403
        assert (await client.get(f"{url}/{version_id}/download")).status_code == 403
        assert (await client.post(url)).status_code == 403
        assert (await client.post(f"{url}/{version_id}/upload-url")).status_code == 403
        app.dependency_overrides[get_current_user] = lambda: user
        session.execute(update(ThesisWork).where(ThesisWork.id == UUID(work_id)).values(status="admitted"))
        session.commit()
        assert (await client.post(url)).status_code == 422
    session.close()
    engine.dispose()


def test_upload_signature_requires_conditional_header(monkeypatch):
    """Включить запрет перезаписи в подписанные параметры S3."""
    from urllib.parse import parse_qs, urlparse

    from pydantic import SecretStr

    monkeypatch.setattr(theses.settings, "thesis_s3_bucket", "test-bucket")
    monkeypatch.setattr(theses.settings, "thesis_s3_access_key", SecretStr("test-key"))
    monkeypatch.setattr(theses.settings, "thesis_s3_secret_key", SecretStr("test-secret"))
    signed_url = theses._sign("put_object", uuid4())
    signed_headers = parse_qs(urlparse(signed_url).query)["X-Amz-SignedHeaders"][0]
    assert "if-none-match" in signed_headers.split(";")


@pytest.mark.asyncio
async def test_review_rework_approval_and_admission(monkeypatch):
    """Проверить отказ без допуска, доработку, рецензию, аудит и событие."""
    from sqlalchemy import select

    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        execution_options={"schema_translate_map": {"app": None, "education": None}},
    )
    for table in (
        ThesisWork.__table__,
        ThesisVersion.__table__,
        ThesisReview.__table__,
        AuditRecord.__table__,
        OutboxEvent.__table__,
    ):
        table.create(engine)
    session = Session(engine, expire_on_commit=False)
    student, teacher = uuid4(), uuid4()
    current = [User(id=str(student), login="student", roles=("student",))]
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(theses.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: current[0]
    app.dependency_overrides[get_access_client] = lambda: Access(UUID(current[0].id))
    app.dependency_overrides[get_lks_session] = lambda: AsyncSessionAdapter(session)
    monkeypatch.setattr(theses, "_sign", lambda method, file_id: "https://example.test")
    monkeypatch.setattr(theses, "_confirm_object", lambda _: None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post(
            "/api/v1/theses",
            json={"type": "course", "student_id": str(student), "supervisor_id": str(teacher)},
        )
        work_id = created.json()["id"]
        base = f"/api/v1/theses/{work_id}"
        first = (await client.post(f"{base}/versions")).json()["version"]["id"]
        assert (await client.post(f"{base}/versions/{first}/confirm")).status_code == 200
        assert (await client.post(f"{base}/submit")).status_code == 200
        current[0] = User(id=str(teacher), login="teacher", roles=("teacher",))
        assert (await client.post(f"{base}/admit")).status_code == 422
        invalid = await client.post(
            f"{base}/versions/{first}/reviews", json={"body": "abc\u0000def", "decision": "rework"}
        )
        assert invalid.status_code == 400 and invalid.json()["code"] == "validation_error"
        session.expire_all()
        assert session.get(ThesisWork, UUID(work_id)).status == "submitted"
        assert not session.scalars(select(ThesisReview)).all()
        assert len(session.scalars(select(AuditRecord)).all()) == 1
        assert len(session.scalars(select(OutboxEvent)).all()) == 1
        review = await client.post(
            f"{base}/versions/{first}/reviews", json={"body": "Доработать", "decision": "rework"}
        )
        assert review.status_code == 201 and review.json()["status"] == "rework"
        current[0] = User(id=str(student), login="student", roles=("student",))
        feedback = f"{base}/rework-feedback"
        result = await client.get(feedback)
        assert result.status_code == 200 and result.headers["Cache-Control"] == "private, no-store"
        assert result.json() == {"version_id": first, "decision": "rework", "body": "Доработать"}
        assert (await client.get(base)).json()["status"] == "rework"
        assert "body" not in (await client.get(base)).json()
        assert "Доработать" not in (await client.get(f"{base}/versions")).text
        assert "Доработать" not in (await client.get("/api/v1/theses?role=student")).text
        assert (await client.post(f"{base}/submit")).status_code == 422
        second = (await client.post(f"{base}/versions")).json()["version"]["id"]
        assert (await client.post(f"{base}/versions/{second}/confirm")).status_code == 200
        assert (await client.get(feedback)).json() == result.json()
        assert (await client.post(f"{base}/submit")).status_code == 200
        assert (await client.get(feedback)).status_code == 404
        current[0] = User(id=str(teacher), login="teacher", roles=("teacher",))
        assert (
            await client.post(f"{base}/versions/{first}/reviews", json={"body": "OK", "decision": "approve"})
        ).status_code == 422
        assert (
            await client.post(f"{base}/versions/{second}/reviews", json={"body": "OK", "decision": "approve"})
        ).status_code == 201
        current[0] = User(id=str(student), login="student", roles=("student",))
        assert (await client.post(f"{base}/submit")).status_code == 422
        third = (await client.post(f"{base}/versions")).json()["version"]["id"]
        assert (await client.post(f"{base}/versions/{third}/confirm")).status_code == 200
        current[0] = User(id=str(teacher), login="teacher", roles=("teacher",))
        assert (await client.post(f"{base}/admit")).status_code == 422
        current[0] = User(id=str(student), login="student", roles=("student",))
        assert (await client.post(f"{base}/submit")).status_code == 200
        current[0] = User(id=str(teacher), login="teacher", roles=("teacher",))
        assert (
            await client.post(f"{base}/versions/{third}/reviews", json={"body": "OK", "decision": "approve"})
        ).status_code == 201
        result = await client.post(f"{base}/admit")
        assert result.status_code == 200 and result.json()["admitted_at"] is not None
        assert (await client.post(f"{base}/admit")).status_code == 422
        events = session.scalars(select(OutboxEvent)).all()
        assert [event.event_type for event in events] == [
            "thesis.submitted",
            "thesis.reviewed",
            "thesis.submitted",
            "thesis.reviewed",
            "thesis.submitted",
            "thesis.reviewed",
            "thesis.admitted",
        ]
        import json

        from app.events.relay import cloud_event

        received = json.loads(cloud_event(events[0]))
        assert received["type"] == "thesis.submitted"
        assert "body" not in events[1].data
        assert received["data"]["work_id"] == work_id
        assert received["data"]["version_id"] == first
        assert len(session.scalars(select(AuditRecord)).all()) == 7
        assert (await client.post(f"{base}/admission:revoke")).status_code == 403
        current[0] = User(id=str(uuid4()), login="admin", roles=("admin",))
        revoked = await client.post(f"{base}/admission:revoke")
        assert revoked.status_code == 200 and revoked.json()["status"] == "rework"
        current[0] = User(id=str(student), login="student", roles=("student",))
        assert (await client.get(feedback)).status_code == 404
        assert (await client.post(f"{base}/submit")).status_code == 422
        assert (await client.post(f"{base}/versions")).status_code == 201
    session.close()
    engine.dispose()


@pytest.mark.asyncio
async def test_list_scoped_and_paginated():
    """Не выдавать чужие работы и не пропускать записи между страницами."""
    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        execution_options={"schema_translate_map": {"app": None, "education": None}},
    )
    for table in (ThesisWork.__table__, ThesisVersion.__table__, ThesisReview.__table__):
        table.create(engine)
    session = Session(engine, expire_on_commit=False)
    teacher, owner, other = uuid4(), uuid4(), uuid4()
    work_ids = [uuid4() for _ in range(4)]
    for index, work_id in enumerate(work_ids):
        session.add(
            ThesisWork(
                id=work_id,
                type="course",
                student_id=owner if index < 3 else other,
                supervisor_id=teacher if index < 3 else uuid4(),
                status="draft",
            )
        )
    session.commit()

    class ScopedAccess:
        async def has_access(self, user_id, resource, resource_id, action):
            return resource == "thesis_work" and resource_id in {str(x) for x in work_ids[:3]}

    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(theses.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: User(
        id=str(teacher), login="teacher", roles=("teacher",)
    )
    app.dependency_overrides[get_access_client] = lambda: ScopedAccess()
    app.dependency_overrides[get_lks_session] = lambda: AsyncSessionAdapter(session)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        first = await client.get("/api/v1/theses", params={"role": "supervisor", "limit": 2})
        assert first.status_code == 200 and len(first.json()["items"]) == 2
        cursor = first.json()["next_cursor"]
        second = await client.get(
            "/api/v1/theses", params={"role": "supervisor", "limit": 2, "cursor": cursor}
        )
        ids = {w["id"] for w in first.json()["items"] + second.json()["items"]}
        assert ids == {str(w) for w in work_ids[:3]}
        assert second.json()["next_cursor"] is None
        assert (await client.get("/api/v1/theses", params={"role": "student"})).status_code == 403
        assert (
            await client.get("/api/v1/theses", params={"role": "supervisor", "status": "approved"})
        ).json()["items"] == []
    session.close()
    engine.dispose()


@pytest.mark.asyncio
async def test_unsubmitted_version_cannot_be_reviewed(monkeypatch):
    """Новая версия после отправки не становится отправленной автоматически."""
    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        execution_options={"schema_translate_map": {"app": None, "education": None}},
    )
    for table in (
        ThesisWork.__table__,
        ThesisVersion.__table__,
        ThesisReview.__table__,
        AuditRecord.__table__,
        OutboxEvent.__table__,
    ):
        table.create(engine)
    session = Session(engine, expire_on_commit=False)
    student, teacher = uuid4(), uuid4()
    current = [User(id=str(student), login="student", roles=("student",))]
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(theses.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: current[0]
    app.dependency_overrides[get_access_client] = lambda: Access(UUID(current[0].id))
    app.dependency_overrides[get_lks_session] = lambda: AsyncSessionAdapter(session)
    monkeypatch.setattr(theses, "_sign", lambda method, file_id: "https://example.test")
    monkeypatch.setattr(theses, "_confirm_object", lambda _: None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post(
            "/api/v1/theses",
            json={"type": "course", "student_id": str(student), "supervisor_id": str(teacher)},
        )
        base = f"/api/v1/theses/{created.json()['id']}"
        first = (await client.post(f"{base}/versions")).json()["version"]["id"]
        assert (await client.post(f"{base}/versions/{first}/confirm")).status_code == 200
        assert (await client.post(f"{base}/submit")).status_code == 200
        assert (await client.post(f"{base}/submit")).status_code == 422
        second = (await client.post(f"{base}/versions")).json()["version"]["id"]
        assert (await client.post(f"{base}/versions/{second}/confirm")).status_code == 200
        current[0] = User(id=str(teacher), login="teacher", roles=("teacher",))
        payload = {"body": "OK", "decision": "approve"}
        assert (await client.post(f"{base}/versions/{second}/reviews", json=payload)).status_code == 422
        current[0] = User(id=str(student), login="student", roles=("student",))
        assert (await client.post(f"{base}/submit")).status_code == 200
        current[0] = User(id=str(teacher), login="admin", roles=("admin",))
        assert (await client.post(f"{base}/versions/{second}/reviews", json=payload)).status_code == 201
    session.close()
    engine.dispose()


@pytest.mark.asyncio
async def test_list_skips_inaccessible_batches_and_filters_student():
    """Найти свои записи за пределами первой сотни, не раскрывая чужие."""
    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        execution_options={"schema_translate_map": {"app": None, "education": None}},
    )
    ThesisWork.__table__.create(engine)
    session = Session(engine, expire_on_commit=False)
    student, other, teacher = uuid4(), uuid4(), uuid4()
    for number in range(1, 106):
        session.add(
            ThesisWork(
                id=UUID(int=number),
                type="course",
                student_id=student if number in {102, 104} else other,
                supervisor_id=teacher,
                status="draft" if number != 104 else "approved",
            )
        )
    session.commit()

    class StudentAccess:
        async def has_access(self, user_id, resource, resource_id, action):
            return resource == "student" and resource_id == str(student) and action == "thesis_create"

    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(theses.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: User(
        id=str(student), login="student", roles=("student",)
    )
    app.dependency_overrides[get_access_client] = lambda: StudentAccess()
    app.dependency_overrides[get_lks_session] = lambda: AsyncSessionAdapter(session)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        first = await client.get("/api/v1/theses", params={"role": "student", "limit": 1})
        assert [x["id"] for x in first.json()["items"]] == [str(UUID(int=102))]
        assert first.json()["next_cursor"] == str(UUID(int=102))
        second = await client.get(
            "/api/v1/theses", params={"role": "student", "limit": 1, "cursor": first.json()["next_cursor"]}
        )
        assert [x["id"] for x in second.json()["items"]] == [str(UUID(int=104))]
        assert second.json()["next_cursor"] is None
        approved = await client.get("/api/v1/theses", params={"role": "student", "status": "approved"})
        assert [x["id"] for x in approved.json()["items"]] == [str(UUID(int=104))]
    session.close()
    engine.dispose()


@pytest.fixture
def work_list_app():
    """Создать тысячу работ с различными владельцами для чтения через API."""
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, execution_options={"schema_translate_map": {"app": None}}
    )
    ThesisWork.__table__.create(engine)
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(theses.router, prefix="/api/v1")
    with Session(engine, expire_on_commit=False) as session:
        session.add_all(
            [
                ThesisWork(
                    id=UUID(int=n),
                    type="course",
                    student_id=UUID(int=n + 1000),
                    supervisor_id=uuid4(),
                    status="draft",
                )
                for n in range(1, 1001)
            ]
        )
        session.commit()
        app.dependency_overrides[get_lks_session] = lambda: AsyncSessionAdapter(session)
        yield app, engine
    engine.dispose()


async def test_reviewer_work_card_and_validation(work_list_app):
    """Открыть карточку по точечному праву на чтение, сохранив ограничения списков."""
    app, _ = work_list_app
    reviewer = User(id=str(uuid4()), login="reviewer", roles=("reviewer",))
    app.dependency_overrides[get_current_user] = lambda: reviewer

    class Assignments:
        async def has_access(self, user_id, resource, resource_id, action):
            return (
                user_id == reviewer.id
                and resource == "thesis_work"
                and (resource_id, action) in {(str(UUID(int=1)), "read"), (str(UUID(int=2)), "thesis_review")}
            )

    app.dependency_overrides[get_access_client] = Assignments
    base = "/api/v1/theses"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for role in ("supervisor", "student"):
            assert (await client.get(base, params={"role": role})).status_code == 403
        for url in (f"{base}?role=supervisor&limit=0", f"{base}/invalid/versions"):
            invalid = await client.get(url)
            assert invalid.status_code == 400 and invalid.json()["code"] == "validation_error"
            assert invalid.headers["content-type"] == "application/problem+json"
        card = await client.get(f"{base}/{UUID(int=1)}")
        assert card.status_code == 200
        assert card.json()["status"] == "draft" and card.json()["type"] == "course"
        assert card.json()["id"] == str(UUID(int=1)) and "body" not in card.json()
        for n in (2, 3):
            assert (await client.get(f"{base}/{UUID(int=n)}")).status_code == 403
        assert (await client.get(f"{base}/{UUID(int=1001)}")).status_code == 404


def test_thesis_problem_contract():
    """Проверить согласованность ошибок входных данных и переходов во всех операциях."""
    from app.main import app

    for path, methods in app.openapi()["paths"].items():
        if path.startswith("/api/v1/theses"):
            for operation in methods.values():
                for code in ("400", "422"):
                    problem = operation["responses"][code]["content"]["application/problem+json"]
                    assert problem["schema"]["$ref"] == "#/components/schemas/Problem"


@pytest.mark.parametrize("role", ["student", "supervisor"])
@pytest.mark.parametrize("visible", [(), (201, 202, 400, 999)])
async def test_sparse_access_scan_is_bounded(work_list_app, role, visible):
    """Ограничить поиск и продолжить его после пустых страниц без утечки чужих ID."""
    app, engine = work_list_app

    class CursorStore(dict):
        async def get(self, key):
            return super().get(key)

        async def set(self, key, position, ex):
            assert ex == 900
            self[key] = position
            return True

    app.state.redis = CursorStore()
    user = User(id=str(uuid4()), login="test", roles=("student", "teacher"))
    app.dependency_overrides[get_current_user] = lambda: user
    calls, queries = [], []
    event.listen(engine, "before_cursor_execute", lambda *_: queries.append(1))

    class ScopedAccess:
        async def has_access(self, user_id, resource, resource_id, action):
            calls.append(resource_id)
            if role == "student":
                assert resource == "student" and action == "thesis_create"
                return UUID(resource_id).int - 1000 in visible
            assert resource == "thesis_work" and action == "read"
            return UUID(resource_id).int in visible

    app.dependency_overrides[get_access_client] = ScopedAccess
    params = {"role": role, "limit": 1, "status": "draft"}
    result = []
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for page in range(20):
            queries.clear()
            calls.clear()
            response = await client.get("/api/v1/theses", params=params)
            assert response.status_code == 200
            assert len(queries) == 1 and len(calls) <= 200, (len(queries), len(calls))
            data = response.json()
            assert len(data["items"]) <= 1
            result.extend(UUID(item["id"]).int for item in data["items"])
            cursor = data["next_cursor"]
            if not page:
                assert not result and cursor
            if cursor is None:
                break
            if cursor.startswith("scan:"):
                assert cursor not in app.state.redis.values()
            else:
                assert UUID(cursor).int in visible
            params["cursor"] = cursor
            if page == 0:
                base = "/api/v1/theses"
                for altered in (
                    {"status": "approved"},
                    {"role": "student" if role == "supervisor" else "supervisor"},
                ):
                    assert (await client.get(base, params=params | altered)).status_code == 400
                app.dependency_overrides[get_current_user] = lambda: User(
                    id=str(uuid4()), login="other", roles=user.roles
                )
                assert (await client.get(base, params=params)).status_code == 400
                app.dependency_overrides[get_current_user] = lambda: user
                store = app.state.redis
                app.state.redis = None
                assert (await client.get(base, params=params)).status_code == 503
                app.state.redis = CursorStore()
                assert (await client.get(base, params=params)).status_code == 400
                app.state.redis = store
        else:
            pytest.fail("Пагинация не завершилась")
    assert result == list(visible)


async def test_scan_cursor_redis_errors():
    """Обработать двоичный ответ Redis и сбои чтения или записи позиции."""
    redis = AsyncMock()
    cursors = ThesisCursors(redis)
    position = uuid4()
    scope = (str(uuid4()), "student", None)
    redis.get.return_value = str(position).encode()
    token = await cursors.save(position, *scope)
    assert await cursors.resolve(token, *scope) == position
    redis.set.side_effect = RedisError()
    redis.get.side_effect = RedisError()
    with pytest.raises(ApiError) as write:
        await cursors.save(position, *scope)
    with pytest.raises(ApiError) as read:
        await cursors.resolve(token, *scope)
    assert read.value.status_code == write.value.status_code == 503


@pytest.mark.parametrize(
    "case,expected",
    [
        ("legacy", 200),
        ("current", 200),
        ("other_student", 403),
        ("mixed_read_only", 403),
        ("reviewer", 403),
        ("admin", 403),
        ("teacher", 403),
        ("unavailable", 503),
        ("other_work", 404),
        ("unconfirmed", 404),
        ("missing_submission", 404),
        ("other_decision", 404),
        ("two_reviews", 404),
        ("newer_review", 404),
        ("wrong_author", 404),
        ("tied", 404),
        ("revoked", 404),
        ("partial", 404),
        ("wrong_link", 404),
        ("no_audit", 404),
        ("submitted", 404),
        ("missing", 404),
    ],
)
async def test_rework_feedback_scope_and_consistency(case, expected):
    """Исключить чтение чужой или неоднозначной рецензии даже с правом на карточку."""
    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        execution_options={"schema_translate_map": {"app": None, "education": None}},
    )
    for table in (ThesisWork, ThesisVersion, ThesisReview, AuditRecord):
        table.__table__.create(engine)
    work_id, version, review, student, actor, author = (uuid4() for _ in range(6))
    roles = {
        "mixed_read_only": ("student", "reviewer"),
        "reviewer": ("reviewer",),
        "admin": ("admin",),
        "teacher": ("teacher",),
    }
    user = User(id=str(actor), login="test", roles=roles.get(case, ("student",)))

    class ResourceAccess:
        async def has_access(self, user_id, resource, resource_id, action):
            if resource == "thesis_work":
                return True
            assert (user_id, resource, resource_id, action) == (
                user.id,
                "student",
                str(student),
                "thesis_create",
            )
            if case == "unavailable":
                raise ApiError(503, "access_unavailable", "Проверка прав недоступна")
            return case not in {"mixed_read_only", "other_student"}

    with Session(engine, expire_on_commit=False) as session:
        session.add(
            ThesisWork(
                id=work_id,
                type="vkr",
                student_id=student,
                supervisor_id=author,
                status="submitted" if case == "submitted" else "rework",
                submitted_version_id=None if case == "missing_submission" else version,
            )
        )
        now = datetime.now(UTC)
        for n in (1, 2, 3):
            key = version if n == 2 else uuid4()
            session.add(
                ThesisVersion(
                    id=key,
                    work_id=uuid4() if case == "other_work" and n == 2 else work_id,
                    n=n,
                    file_id=uuid4(),
                    uploaded_at=None if case == "unconfirmed" and n == 2 else now,
                )
            )
            if n < 3 or case == "newer_review":
                session.add(
                    ThesisReview(
                        id=review if n == 2 else uuid4(),
                        version_id=key,
                        decision="approve" if case == "other_decision" else "rework",
                        author_id=author,
                        body=f"Текст {n}",
                    )
                )
        if case == "two_reviews":
            session.add(ThesisReview(version_id=version, author_id=author, decision="reject", body="Другое"))
        after = {"status": "rework", "review_id": str(review), "version_id": str(version)}
        if case in {"legacy", "newer_review", "revoked"}:
            after = {"status": "rework"}
        if case == "partial":
            del after["review_id"]
        if case == "wrong_link":
            after["review_id"] = str(uuid4())
        if case != "no_audit":
            session.add(
                AuditRecord(
                    entity="thesis_work",
                    entity_id=work_id,
                    action="revoke_admission" if case == "revoked" else "review",
                    actor_id=uuid4() if case == "wrong_author" else author,
                    before={"status": "in_review"},
                    after=after,
                    created_at=now,
                )
            )
        if case == "tied":
            session.add(
                AuditRecord(
                    entity="thesis_work",
                    entity_id=work_id,
                    action="review",
                    actor_id=author,
                    before={"status": "submitted"},
                    after=after,
                    created_at=now,
                )
            )
        session.commit()
        app = FastAPI()
        register_exception_handlers(app)
        app.include_router(theses.router, prefix="/api/v1")
        app.dependency_overrides[get_current_user] = lambda: user
        app.dependency_overrides[get_lks_session] = lambda: AsyncSessionAdapter(session)
        app.dependency_overrides[get_access_client] = ResourceAccess
        target = uuid4() if case == "missing" else work_id
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get(f"/api/v1/theses/{target}/rework-feedback")
        assert response.status_code == expected
        if expected == 200:
            assert response.json() == {"version_id": str(version), "decision": "rework", "body": "Текст 2"}
        else:
            assert "Текст" not in response.text
    engine.dispose()
