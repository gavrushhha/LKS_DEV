"""HTTP-сценарии справок с настоящими транзакциями PostgreSQL."""

import asyncio
import os
import subprocess
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import delete, func, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.access_deps import get_access_client
from app.core.config import settings
from app.core.deps import User, get_current_user
from app.core.errors import ApiError
from app.core.lks_db import get_lks_session
from app.integrations.access import AccessClient
from app.integrations.sick_leave_files import S3SickLeaveFiles, get_sick_leave_files
from app.main import app
from app.models.journal import AuditRecord
from app.models.outbox import OutboxEvent
from app.models.sick_leave import SickLeave, SickLeaveUpload
from app.schemas.sick_leave import SickLeaveUploadForm

pytestmark = pytest.mark.integration
PAYLOAD = {
    "from": "2026-12-01",
    "to": "2026-12-03",
    "media_type": "application/pdf",
    "size_bytes": 12,
    "consent": True,
    "note": "Тестовая медицинская заметка",
}


@pytest.fixture(scope="module")
def api_dsn():
    """Применить миграции только к явно выделенной тестовой базе."""
    dsn = os.getenv("LKS_SICK_LEAVE_TEST_DSN", "")
    if not dsn:
        pytest.skip("Нужна PostgreSQL в LKS_SICK_LEAVE_TEST_DSN")
    url = make_url(dsn)
    assert url.drivername == "postgresql+asyncpg" and (url.database or "").endswith("_test")
    subprocess.run(  # noqa: S603
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=Path(__file__).resolve().parents[2],
        env=os.environ | {"APP_ENV": "dev", "LKS_DB_DSN": dsn},
        check=True,
    )
    return dsn


class TestFiles:
    """Явная заглушка файлов с успешной загрузкой и управляемыми отказами."""

    __test__ = False

    def __init__(self):
        self.uploaded = set()
        self.sealed = []

    async def upload_form(self, file_id, media_type, size):
        """Выдать тестовую форму без обращения к сети."""
        return SickLeaveUploadForm(url="https://files.invalid", fields={"key": str(file_id)})

    async def seal(self, file_id, media_type, size):
        """Разрешить отправку только после явной тестовой загрузки."""
        await asyncio.sleep(0.01)
        if file_id not in self.uploaded:
            raise ApiError(409, "sick_leave_file_missing", "Файл ещё не загружен")
        self.sealed.append(file_id)


@pytest.fixture
async def api(api_dsn, monkeypatch):
    """Изолировать пользователей и чистить записи после реальных commit."""
    engine = create_async_engine(api_dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    actor, other = uuid4(), uuid4()
    files = TestFiles()
    provider = AsyncMock(has_access=AsyncMock(return_value=True))
    user = User(id=str(actor), login="test", roles=("student",))

    async def session_dep():
        async with sessions() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_lks_session, session_dep)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    monkeypatch.setitem(app.dependency_overrides, get_access_client, lambda: AccessClient(provider))
    monkeypatch.setitem(app.dependency_overrides, get_sick_leave_files, lambda: files)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield SimpleNamespace(
                client=client, actor=actor, other=other, files=files, sessions=sessions, provider=provider
            )
    finally:
        async with sessions() as session, session.begin():
            ids = list(
                await session.scalars(
                    select(SickLeave.id).where(
                        SickLeave.student_id.in_([actor, other]),
                    )
                )
            )
            await session.execute(delete(SickLeaveUpload).where(SickLeaveUpload.sick_leave_id.in_(ids)))
            await session.execute(delete(SickLeave).where(SickLeave.id.in_(ids)))
            await session.execute(delete(AuditRecord).where(AuditRecord.entity_id.in_(ids)))
            await session.execute(delete(OutboxEvent).where(OutboxEvent.subject.in_([str(i) for i in ids])))
        await engine.dispose()


async def create(api, **changes):
    """Создать справку через HTTP и вернуть её карточку."""
    response = await api.client.post("/api/v1/sick-leaves", json=PAYLOAD | changes)
    assert response.status_code == 201, response.text
    return response.json()["sick_leave"]


async def test_create_submit_own_and_repeated_submit(api):
    """Проверить отправку, собственное чтение и отсутствие повторного события."""
    doc = await create(api)
    assert doc["student_id"] == str(api.actor) and doc["status"] == "draft" and doc["consent_at"]
    api.files.uploaded.add(UUID(doc["file_id"]))
    path = f"/api/v1/sick-leaves/{doc['id']}"
    for _ in range(2):
        response = await api.client.post(path + "/submit", json={"consent": True})
        assert response.status_code == 200 and response.json()["status"] == "submitted"
    assert len(api.files.sealed) == 1
    assert (await api.client.get(path)).json()["consent_at"] == doc["consent_at"]
    assert (await api.client.get("/api/v1/sick-leaves")).json()["items"][0]["id"] == doc["id"]
    async with api.sessions() as session:
        events = list(await session.scalars(select(OutboxEvent).where(OutboxEvent.subject == doc["id"])))
        audits = list(
            await session.scalars(select(AuditRecord).where(AuditRecord.entity_id == UUID(doc["id"])))
        )
        assert len(events) == 1 and events[0].event_type == "sick_leave.submitted"
        assert set(events[0].data) == {"sick_leave_id", "student_id", "from", "to"}
        assert {a.action for a in audits} == {"created", "submitted"}
        assert all("note" not in str(a.after) for a in audits)


@pytest.mark.parametrize("consent", [False, None])
async def test_missing_consent_cannot_create_or_submit(api, consent):
    """Вернуть 403 при отсутствии явного согласия без изменения справки."""
    payload = PAYLOAD | {"consent": consent}
    if consent is None:
        del payload["consent"]
    response = await api.client.post("/api/v1/sick-leaves", json=payload)
    assert response.status_code == 403
    doc = await create(api)
    response = await api.client.post(
        f"/api/v1/sick-leaves/{doc['id']}/submit", json={} if consent is None else {"consent": False}
    )
    assert response.status_code == 403
    response = await api.client.post(f"/api/v1/sick-leaves/{doc['id']}/submit")
    assert response.status_code == 403
    assert (await api.client.get(f"/api/v1/sick-leaves/{doc['id']}")).json()["status"] == "draft"


@pytest.mark.parametrize(
    "changes,expected",
    [
        ({"media_type": "text/plain"}, 400),
        ({"size_bytes": 0}, 400),
        ({"size_bytes": 10 * 1024 * 1024 + 1}, 413),
        ({"size_bytes": "12"}, 400),
        ({"from": "2026-12-04"}, 400),
        ({"student_id": str(uuid4())}, 400),
        ({"file_id": str(uuid4())}, 400),
        ({"consent": "true"}, 400),
    ],
)
async def test_invalid_create_does_not_persist(api, changes, expected):
    """Отклонить неверные метаданные и подмену владельца или файла."""
    response = await api.client.post("/api/v1/sick-leaves", json=PAYLOAD | changes)
    assert response.status_code == expected, response.text
    assert response.headers["content-type"] == "application/problem+json"
    assert (await api.client.get("/api/v1/sick-leaves")).json()["items"] == []


async def test_unuploaded_file_does_not_submit(api):
    """Оставить черновик без события, если файл не был загружен."""
    doc = await create(api)
    response = await api.client.post(f"/api/v1/sick-leaves/{doc['id']}/submit", json={"consent": True})
    assert response.status_code == 409
    async with api.sessions() as session:
        assert (await session.get(SickLeave, UUID(doc["id"]))).status == "draft"
        assert (
            await session.scalar(
                select(func.count())
                .select_from(OutboxEvent)
                .where(
                    OutboxEvent.subject == doc["id"],
                )
            )
            == 0
        )


async def test_foreign_documents_and_pagination(api):
    """Не включать чужие справки в список и запретить чтение или отправку по UUID."""
    docs = [await create(api) for _ in range(3)]
    async with api.sessions() as session, session.begin():
        doc = SickLeave(student_id=api.other, from_date=date(2026, 12, 1), to_date=date(2026, 12, 1))
        session.add(doc)
        await session.flush()
        foreign = str(doc.id)
    path = f"/api/v1/sick-leaves/{foreign}"
    assert (await api.client.get(path)).status_code == 403
    assert (await api.client.post(path + "/submit", json={"consent": True})).status_code == 403
    first = (await api.client.get("/api/v1/sick-leaves?limit=2")).json()
    second = (
        await api.client.get("/api/v1/sick-leaves", params={"cursor": first["next_cursor"], "limit": 2})
    ).json()
    assert {d["id"] for d in first["items"] + second["items"]} == {d["id"] for d in docs}
    assert second["next_cursor"] is None
    assert (await api.client.get(f"/api/v1/sick-leaves/{uuid4()}")).status_code == 404


async def test_denied_and_unavailable_access(api):
    """Закрыть доступ при отказе или сбое внешнего решения."""
    api.provider.has_access.return_value = False
    assert (await api.client.get("/api/v1/sick-leaves")).status_code == 403
    assert (await api.client.post("/api/v1/sick-leaves", json=PAYLOAD)).status_code == 403
    api.provider.has_access.side_effect = ConnectionError()
    assert (await api.client.get("/api/v1/sick-leaves")).status_code == 503


@pytest.mark.parametrize("roles", [("teacher",), ("methodist",), ("admin",)])
async def test_staff_role_does_not_grant_student_operations(api, monkeypatch, roles):
    """Не расширять личные операции студента ролью сотрудника."""
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User(id=str(api.actor), login="test", roles=roles)
    )
    assert (await api.client.get("/api/v1/sick-leaves")).status_code == 403
    api.provider.has_access.assert_not_awaited()


async def test_missing_authentication(api, monkeypatch):
    """Не пускать неаутентифицированного посетителя."""
    monkeypatch.delitem(app.dependency_overrides, get_current_user)
    assert (await api.client.get("/api/v1/sick-leaves")).status_code == 401


async def test_parallel_submit_creates_one_event(api):
    """Сериализовать конкурентную отправку одной справки блокировкой строки."""
    doc = await create(api)
    api.files.uploaded.add(UUID(doc["file_id"]))
    responses = await asyncio.gather(
        *[
            api.client.post(f"/api/v1/sick-leaves/{doc['id']}/submit", json={"consent": True})
            for _ in range(3)
        ]
    )
    assert [r.status_code for r in responses] == [200, 200, 200]
    assert len(api.files.sealed) == 1
    async with api.sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(OutboxEvent)
                .where(
                    OutboxEvent.subject == doc["id"],
                )
            )
            == 1
        )


async def test_outbox_failure_rolls_back_status_and_audit(api, monkeypatch):
    """Откатить отправку целиком при недоступности записи события."""
    doc = await create(api)
    api.files.uploaded.add(UUID(doc["file_id"]))
    monkeypatch.setattr(
        "app.services.sick_leave.publish",
        AsyncMock(
            side_effect=ApiError(
                503,
                "outbox_unavailable",
                "Очередь недоступна",
            )
        ),
    )
    response = await api.client.post(f"/api/v1/sick-leaves/{doc['id']}/submit", json={"consent": True})
    assert response.status_code == 503
    async with api.sessions() as session:
        assert (await session.get(SickLeave, UUID(doc["id"]))).status == "draft"
        audits = list(
            await session.scalars(
                select(AuditRecord).where(
                    AuditRecord.entity_id == UUID(doc["id"]),
                )
            )
        )
        assert [a.action for a in audits] == ["created"]


async def test_storage_unavailable_does_not_create(api, monkeypatch):
    """Не сохранять черновик, если подписать загрузку не удалось."""
    monkeypatch.setattr(
        api.files,
        "upload_form",
        AsyncMock(
            side_effect=ApiError(
                503,
                "sick_leave_files_unavailable",
                "Хранилище недоступно",
            )
        ),
    )
    assert (await api.client.post("/api/v1/sick-leaves", json=PAYLOAD)).status_code == 503
    assert (await api.client.get("/api/v1/sick-leaves")).json()["items"] == []


async def test_configured_maximum_is_enforced(api, monkeypatch):
    """Применить настроенный предел, включая ранее созданный черновик."""
    doc = await create(api)
    monkeypatch.setattr(settings, "sick_leave_max_file_bytes", 11)
    assert (await api.client.post("/api/v1/sick-leaves", json=PAYLOAD)).status_code == 413
    assert (
        await api.client.post(f"/api/v1/sick-leaves/{doc['id']}/submit", json={"consent": True})
    ).status_code == 413


@pytest.mark.parametrize(
    "media_type,content",
    [
        ("application/pdf", b"%PDF-1.7\ntest"),
        ("image/png", b"\x89PNG\r\n\x1a\ntest"),
        ("image/jpeg", b"\xff\xd8\xfftest"),
    ],
)
async def test_real_s3_upload_and_submit(api, monkeypatch, media_type, content):
    """Загрузить байты в выделенное S3, отправить через API и проверить защиту копии."""
    bucket = os.getenv("LKS_SICK_LEAVE_S3_TEST_BUCKET", os.getenv("LKS_T21_S3_TEST_BUCKET", ""))
    endpoint = os.getenv("LKS_SICK_LEAVE_S3_TEST_ENDPOINT", os.getenv("LKS_T21_S3_TEST_ENDPOINT", ""))
    key = os.getenv("LKS_SICK_LEAVE_S3_TEST_ACCESS_KEY", os.getenv("LKS_T21_S3_TEST_ACCESS_KEY", ""))
    secret = os.getenv("LKS_SICK_LEAVE_S3_TEST_SECRET_KEY", os.getenv("LKS_T21_S3_TEST_SECRET_KEY", ""))
    if not all((bucket, endpoint, key, secret)):
        pytest.skip("Нужен выделенный S3 для проверки загруженных байтов")
    assert bucket.endswith("-test")
    monkeypatch.setattr(settings, "sick_leave_s3_bucket", bucket)
    monkeypatch.setattr(settings, "sick_leave_s3_endpoint_url", endpoint)
    monkeypatch.setattr(settings, "sick_leave_s3_access_key", SecretStr(key))
    monkeypatch.setattr(settings, "sick_leave_s3_secret_key", SecretStr(secret))
    adapter = S3SickLeaveFiles()
    monkeypatch.setitem(app.dependency_overrides, get_sick_leave_files, lambda: adapter)
    response = await api.client.post(
        "/api/v1/sick-leaves",
        json=PAYLOAD
        | {
            "media_type": media_type,
            "size_bytes": len(content),
        },
    )
    assert response.status_code == 201, response.text
    result = response.json()
    form, doc = result["upload"], result["sick_leave"]
    client = adapter._client()
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=10) as uploader:
            for fields, body in [
                (form["fields"], content + b"oversized"),
                (form["fields"] | {"Content-Type": "text/plain"}, content),
                (form["fields"] | {"key": f"sick-leaves/submitted/{doc['file_id']}"}, content),
            ]:
                rejected = await uploader.post(
                    form["url"], data=fields, files={"file": ("test", body, media_type)}
                )
                assert rejected.status_code in {400, 403}, rejected.text
            uploaded = await uploader.post(
                form["url"], data=form["fields"], files={"file": ("test", content, media_type)}
            )
            assert uploaded.status_code in {200, 201, 204}, uploaded.text
            submitted = await api.client.post(
                f"/api/v1/sick-leaves/{doc['id']}/submit", json={"consent": True}
            )
            assert submitted.status_code == 200 and submitted.json()["status"] == "submitted"
            # Форма может повторно загрузить черновик, но ключ отправленного файла ей недоступен.
            replacement = b"x" * len(content)
            replaced = await uploader.post(
                form["url"], data=form["fields"], files={"file": ("test", replacement, media_type)}
            )
            assert replaced.status_code in {200, 201, 204}
            duplicate = await api.client.post(
                f"/api/v1/sick-leaves/{doc['id']}/submit", json={"consent": True}
            )
            assert duplicate.status_code == 200
        stored = client.get_object(Bucket=bucket, Key=f"sick-leaves/submitted/{doc['file_id']}")
        try:
            assert stored["Body"].read() == content
        finally:
            stored["Body"].close()
    finally:
        for folder in ("uploads", "submitted"):
            client.delete_object(Bucket=bucket, Key=f"sick-leaves/{folder}/{doc['file_id']}")
        client.close()
