"""Проверка API создания работ и истории версий."""

from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import create_engine, event, update
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.v1 import theses
from app.core.access_deps import get_access_client
from app.core.deps import User, get_current_user
from app.core.errors import ApiError, register_exception_handlers
from app.core.lks_db import get_lks_session
from app.models.thesis import ThesisReview, ThesisVersion, ThesisWork


class AsyncSessionAdapter:
    """Выполнить SQLAlchemy-запросы теста в изолированной SQLite."""

    def __init__(self, session):
        self.session = session

    def add(self, obj):
        self.session.add(obj)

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
        "sqlite://", poolclass=StaticPool, execution_options={"schema_translate_map": {"app": None}}
    )
    event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
    for table in (ThesisWork.__table__, ThesisVersion.__table__, ThesisReview.__table__):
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
