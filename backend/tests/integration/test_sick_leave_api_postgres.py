"""HTTP-сценарии справок с настоящими транзакциями PostgreSQL."""

import asyncio
import json
import os
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import delete, func, select, text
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
from app.models.journal import (
    Attendance,
    AttendanceBulkRequestRecord,
    AuditRecord,
    JournalStudent,
    Lesson,
    Offering,
    Statement,
)
from app.models.outbox import OutboxEvent
from app.models.schedule_dictionary import ScheduleGroup
from app.models.sick_leave import (
    SickLeave,
    SickLeaveLesson,
    SickLeaveNotification,
    SickLeaveNotificationBatch,
    SickLeaveUpload,
)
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
        self.downloads = []

    async def upload_form(self, file_id, media_type, size):
        """Выдать тестовую форму без обращения к сети."""
        return SickLeaveUploadForm(url="https://files.invalid", fields={"key": str(file_id)})

    async def seal(self, file_id, media_type, size):
        """Разрешить отправку только после явной тестовой загрузки."""
        await asyncio.sleep(0.01)
        if file_id not in self.uploaded:
            raise ApiError(409, "sick_leave_file_missing", "Файл ещё не загружен")
        self.sealed.append(file_id)

    async def download(self, file_id, media_type, size):
        """Вернуть тестовый PDF только для ранее отправленного файла."""
        self.downloads.append(file_id)
        return b"%PDF-test123"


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
            await session.execute(
                delete(SickLeaveNotification).where(SickLeaveNotification.sick_leave_id.in_(ids))
            )
            await session.execute(
                delete(SickLeaveNotificationBatch).where(SickLeaveNotificationBatch.sick_leave_id.in_(ids))
            )
            await session.execute(delete(SickLeaveLesson).where(SickLeaveLesson.sick_leave_id.in_(ids)))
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
        batch = await session.get(SickLeaveNotificationBatch, UUID(doc["id"]))
        assert batch is not None and batch.planned_at is None and batch.group_id is None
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
            # Запоздалая запись от отменённой попытки не должна перезаписать отправленный объект.
            changed = content[:-1] + b"X"
            assert (
                await uploader.post(
                    form["url"], data=form["fields"], files={"file": ("test", changed, media_type)}
                )
            ).status_code in {200, 201, 204}
            with pytest.raises(ApiError) as failure:
                await adapter.seal(UUID(doc["file_id"]), media_type, len(content))
            assert failure.value.code == "sick_leave_file_conflict"
            downloaded = await api.client.get(f"/api/v1/sick-leaves/{doc['id']}/file")
            assert downloaded.status_code == 200 and downloaded.content == content
            assert "attachment" in downloaded.headers["content-disposition"]
        stored = client.get_object(Bucket=bucket, Key=f"sick-leaves/submitted/{doc['file_id']}")
        try:
            assert stored["Body"].read() == content
        finally:
            stored["Body"].close()
    finally:
        for folder in ("uploads", "submitted"):
            client.delete_object(Bucket=bucket, Key=f"sick-leaves/{folder}/{doc['file_id']}")
        client.close()


@pytest.fixture
async def journal_absences(api):
    """Подготовить разные статусы, границы периода и чужие пропуски в отдельной группе."""
    group, offering, teacher, period = str(uuid4().int % 10**18), uuid4(), uuid4(), uuid4()
    lessons, marks = [], []
    for day, status, student, deleted in [
        (1, "absent", api.actor, False),
        (2, "excused", api.actor, False),
        (3, "sick", api.actor, False),
        (2, "present", api.actor, False),
        (2, "late", api.actor, False),
        (2, "absent", api.actor, True),
        (4, "absent", api.actor, False),
        (2, "absent", api.other, False),
    ]:
        lesson = Lesson(
            id=uuid4(),
            offering_id=offering,
            date=date(2026, 12, day),
            pair_number=1,
            lesson_type="lecture",
            extra=True,
        )
        lessons.append(lesson)
        marks.append(
            Attendance(
                id=uuid4(),
                lesson_id=lesson.id,
                student_id=student,
                status=status,
                absence_valid=False,
                deleted_at=datetime.now(UTC) if deleted else None,
            )
        )
    async with api.sessions() as session, session.begin():
        session.add(ScheduleGroup(source_id=group))
        session.add_all(
            [
                JournalStudent(id=student, group_id=group, name="Тестовый студент")
                for student in (api.actor, api.other)
            ]
        )
        await session.flush()
        session.add(
            Offering(
                id=offering, curriculum_unit_id=uuid4(), teacher_id=teacher, group_id=group, period_id=period
            )
        )
        await session.flush()
        session.add_all(lessons)
        await session.flush()
        session.add_all(marks)
    try:
        yield SimpleNamespace(
            group=group, offering=offering, teacher=teacher, period=period, lessons=lessons, marks=marks
        )
    finally:
        lesson_ids, mark_ids = [lesson.id for lesson in lessons], [mark.id for mark in marks]
        async with api.sessions() as session, session.begin():
            await session.execute(delete(SickLeaveLesson).where(SickLeaveLesson.lesson_id.in_(lesson_ids)))
            await session.execute(
                delete(AttendanceBulkRequestRecord).where(AttendanceBulkRequestRecord.offering_id == offering)
            )
            await session.execute(delete(Attendance).where(Attendance.id.in_(mark_ids)))
            await session.execute(delete(Statement).where(Statement.offering_id == offering))
            await session.execute(delete(Lesson).where(Lesson.id.in_(lesson_ids)))
            await session.execute(delete(Offering).where(Offering.id == offering))
            await session.execute(delete(JournalStudent).where(JournalStudent.id.in_([api.actor, api.other])))
            await session.execute(delete(ScheduleGroup).where(ScheduleGroup.source_id == group))
            await session.execute(delete(AuditRecord).where(AuditRecord.entity_id.in_(mark_ids)))
            await session.execute(
                delete(OutboxEvent).where(OutboxEvent.subject.in_([str(i) for i in mark_ids]))
            )


async def submitted(api, **changes):
    """Создать и отправить справку через HTTP с выбранными занятиями."""
    doc = await create(api)
    api.files.uploaded.add(UUID(doc["file_id"]))
    response = await api.client.post(
        f"/api/v1/sick-leaves/{doc['id']}/submit", json={"consent": True} | changes
    )
    assert response.status_code == 200, response.text
    return doc


def as_staff(api, journal, monkeypatch, roles=("teacher",), actor=None):
    """Использовать отдельную доверенную личность сотрудника для API журнала."""
    monkeypatch.setitem(
        app.dependency_overrides,
        get_current_user,
        lambda: User(id=str(actor or journal.teacher), login="staff", roles=roles),
    )


def respectful_path(journal, index=0):
    """Получить URL изменения существующего пропуска в журнале."""
    return f"/api/v1/journal/offerings/{journal.offering}/attendance/{journal.marks[index].id}/respectful"


async def test_propose_absences_and_submit_links_once(api, journal_absences):
    """Включить обе границы периода, исключить чужие/удалённые/непропущенные и не создавать дубли."""
    journal = journal_absences
    doc = await create(api)
    path = f"/api/v1/sick-leaves/{doc['id']}"
    first = (await api.client.get(path + "/absences?limit=2")).json()
    second = (
        await api.client.get(path + "/absences", params={"limit": 2, "cursor": first["next_cursor"]})
    ).json()
    rows = first["items"] + second["items"]
    assert {row["lesson_id"] for row in rows} == {str(lesson.id) for lesson in journal.lessons[:3]}
    assert not any(row["linked"] or row["respectful"] for row in rows)
    assert second["next_cursor"] is None
    api.files.uploaded.add(UUID(doc["file_id"]))
    responses = await asyncio.gather(
        *[api.client.post(path + "/submit", json={"consent": True}) for _ in range(3)]
    )
    assert [r.status_code for r in responses] == [200, 200, 200]
    rows = (await api.client.get(path + "/absences")).json()["items"]
    assert len(rows) == 3 and all(row["linked"] for row in rows)
    # Отправка студентом связывает справку, но не обходит права записи посещаемости.
    assert not any(row["respectful"] for row in rows)
    async with api.sessions() as session:
        links = list(
            await session.scalars(
                select(SickLeaveLesson.lesson_id).where(
                    SickLeaveLesson.sick_leave_id == UUID(doc["id"]),
                )
            )
        )
        assert len(links) == 3
        batch = await session.get(SickLeaveNotificationBatch, UUID(doc["id"]))
        assert batch.group_id == journal.group


async def _wait_for_journal_lock(api):
    """Дождаться реального ожидания блокировки в выделенной тестовой базе."""
    async with asyncio.timeout(10):
        while True:
            async with api.sessions() as session:
                if await session.scalar(
                    text(
                        "SELECT EXISTS (SELECT FROM pg_stat_activity WHERE datname = current_database() "
                        "AND cardinality(pg_blocking_pids(pid)) > 0)"
                    )
                ):
                    return
            await asyncio.sleep(0.01)


async def test_submit_and_bulk_update_do_not_deadlock(api, journal_absences, monkeypatch):
    """Сохранить отправку и смену статуса при конкуренции за одно занятие."""
    journal = journal_absences
    seal = api.files.seal
    sealing = asyncio.Event()

    async def delayed_seal(*args):
        sealing.set()
        await _wait_for_journal_lock(api)
        await seal(*args)

    monkeypatch.setattr(api.files, "seal", delayed_seal)
    async with asyncio.timeout(20), asyncio.TaskGroup() as tasks:
        submit = tasks.create_task(submitted(api))
        await sealing.wait()
        as_staff(api, journal, monkeypatch)
        bulk = await api.client.post(
            f"/api/v1/journal/offerings/{journal.offering}/attendance:bulk",
            headers={"Idempotency-Key": str(uuid4())},
            json={
                "lesson_id": str(journal.lessons[0].id),
                "items": [{"student_id": str(api.actor), "status": "present"}],
            },
        )
    assert bulk.status_code == 200 and bulk.json()["updated"] == 1
    async with api.sessions() as session:
        assert (await session.get(Attendance, journal.marks[0].id)).status == "present"
        assert await session.get(SickLeaveLesson, (UUID(submit.result()["id"]), journal.lessons[0].id))


async def test_submit_rechecks_absence_after_waiting_for_lesson(api, journal_absences):
    """Исключить отметку, которая перестала быть пропуском за время ожидания."""
    journal = journal_absences
    async with asyncio.timeout(20), asyncio.TaskGroup() as tasks:
        async with api.sessions() as session, session.begin():
            await session.get(Lesson, journal.lessons[0].id, with_for_update=True)
            submit = tasks.create_task(submitted(api))
            await _wait_for_journal_lock(api)
            mark = await session.get(Attendance, journal.marks[0].id, with_for_update=True)
            mark.status = "present"
    async with api.sessions() as session:
        linked = await session.scalars(
            select(SickLeaveLesson.lesson_id).where(
                SickLeaveLesson.sick_leave_id == UUID(submit.result()["id"])
            )
        )
        assert set(linked) == {lesson.id for lesson in journal.lessons[1:3]}


async def test_selected_lessons_are_deduplicated_and_fixed_after_submit(api, journal_absences):
    """Привязать только выбранное занятие, не дублировать UUID и запретить смену выбора."""
    journal = journal_absences
    selected = str(journal.lessons[0].id)
    doc = await submitted(api, lesson_ids=[selected, selected])
    path = f"/api/v1/sick-leaves/{doc['id']}"
    rows = (await api.client.get(path + "/absences")).json()["items"]
    assert {r["lesson_id"] for r in rows if r["linked"]} == {selected}
    assert (
        await api.client.post(path + "/submit", json={"consent": True, "lesson_ids": [selected]})
    ).status_code == 200
    changed = await api.client.post(path + "/submit", json={"consent": True, "lesson_ids": []})
    assert changed.status_code == 409


@pytest.mark.parametrize("index", [3, 4, 5, 6, 7, None])
async def test_cannot_link_present_foreign_deleted_or_outside_period(api, journal_absences, index):
    """Отклонить весь выбор без частичных связей при неподходящем UUID занятия."""
    doc = await create(api)
    journal = journal_absences
    selected = journal.lessons[index].id if index is not None else uuid4()
    response = await api.client.post(
        f"/api/v1/sick-leaves/{doc['id']}/submit",
        json={
            "consent": True,
            "lesson_ids": [str(journal.lessons[0].id), str(selected)],
        },
    )
    assert response.status_code == 400
    async with api.sessions() as session:
        assert (await session.get(SickLeave, UUID(doc["id"]))).status == "draft"
        assert not list(
            await session.scalars(
                select(SickLeaveLesson).where(
                    SickLeaveLesson.sick_leave_id == UUID(doc["id"]),
                )
            )
        )


async def test_links_rollback_with_outbox_failure(api, journal_absences, monkeypatch):
    """Откатить связи вместе со статусом при отказе записи события отправки."""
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
        assert await session.get(SickLeaveNotificationBatch, UUID(doc["id"])) is None
    assert not any(
        r["linked"]
        for r in (
            await api.client.get(
                f"/api/v1/sick-leaves/{doc['id']}/absences",
            )
        ).json()["items"]
    )


async def test_foreign_sick_leave_cannot_expose_absences(api, journal_absences, monkeypatch):
    """Не раскрыть пропуски справки другого студента даже с разрешающим access."""
    doc = await create(api)
    monkeypatch.setitem(
        app.dependency_overrides,
        get_current_user,
        lambda: User(id=str(api.other), login="other", roles=("student",)),
    )
    assert (await api.client.get(f"/api/v1/sick-leaves/{doc['id']}/absences")).status_code == 403


async def test_journal_api_marks_respectful_once_and_keeps_status(api, journal_absences, monkeypatch):
    """Пометить через API преподавателя, сохранить полный аудит и одно событие при гонке повторов."""
    journal = journal_absences
    doc = await submitted(api)
    as_staff(api, journal, monkeypatch)
    responses = await asyncio.gather(
        *[api.client.post(respectful_path(journal), json={"sick_leave_id": doc["id"]}) for _ in range(3)]
    )
    assert [r.status_code for r in responses] == [200, 200, 200], [r.text for r in responses]
    assert sum(r.json()["changed"] for r in responses) == 1
    async with api.sessions() as session:
        mark = await session.get(Attendance, journal.marks[0].id)
        assert mark.status == "absent" and mark.absence_valid is True
        audits = list(await session.scalars(select(AuditRecord).where(AuditRecord.entity_id == mark.id)))
        events = list(await session.scalars(select(OutboxEvent).where(OutboxEvent.subject == str(mark.id))))
        assert len(audits) == len(events) == 1
        assert audits[0].before["absence_valid"] is False and audits[0].after["absence_valid"] is True
        assert audits[0].actor_id == journal.teacher
        assert events[0].event_type == "attendance.marked"
        assert "note" not in str(audits[0].after) + str(events[0].data)


@pytest.mark.parametrize("role", ["student", "parent", "curator"])
async def test_student_cannot_self_approve_absence(api, journal_absences, monkeypatch, role):
    """Запретить самоподтверждение справки ролями без права записи журнала."""
    doc = await submitted(api)
    as_staff(api, journal_absences, monkeypatch, roles=(role,), actor=api.actor)
    assert (
        await api.client.post(respectful_path(journal_absences), json={"sick_leave_id": doc["id"]})
    ).status_code == 403


@pytest.mark.parametrize("status", ["formed", "signed", "closed", "unmapped"])
async def test_closed_statement_blocks_respectful_update(api, journal_absences, monkeypatch, status):
    """Не менять пропуск при фиксации, подписи, закрытии или неизвестном состоянии ведомости."""
    journal = journal_absences
    doc = await submitted(api)
    async with api.sessions() as session, session.begin():
        session.add(
            Statement(
                offering_id=journal.offering, period_id=journal.period, version=1, status=status, rows=[]
            )
        )
    as_staff(api, journal, monkeypatch, roles=("admin",))
    response = await api.client.post(respectful_path(journal), json={"sick_leave_id": doc["id"]})
    assert response.status_code == (503 if status == "unmapped" else 403), response.text
    async with api.sessions() as session:
        assert (await session.get(Attendance, journal.marks[0].id)).absence_valid is False


async def test_changed_presence_cannot_be_overwritten(api, journal_absences, monkeypatch):
    """Не восстановить старый пропуск, если преподаватель уже отметил присутствие."""
    journal = journal_absences
    doc = await submitted(api)
    async with api.sessions() as session, session.begin():
        mark = await session.get(Attendance, journal.marks[0].id)
        mark.status = "present"
    as_staff(api, journal, monkeypatch)
    response = await api.client.post(respectful_path(journal), json={"sick_leave_id": doc["id"]})
    assert response.status_code == 409
    async with api.sessions() as session:
        mark = await session.get(Attendance, journal.marks[0].id)
        assert mark.status == "present" and mark.absence_valid is False


async def test_no_link_or_draft_cannot_justify_absence(api, journal_absences, monkeypatch):
    """Требовать отправленную справку с явной связью, а не произвольный UUID документа."""
    draft = await create(api)
    doc = await submitted(api, lesson_ids=[])
    as_staff(api, journal_absences, monkeypatch)
    for document_id in [draft["id"], doc["id"], str(uuid4())]:
        response = await api.client.post(
            respectful_path(journal_absences), json={"sick_leave_id": document_id}
        )
        assert response.status_code == 409


@pytest.mark.parametrize("resource", ["offering", "group"])
async def test_resource_denial_and_revocation_block_replay(api, journal_absences, monkeypatch, resource):
    """Повторно проверить права преподавателя и группы после успешного запроса."""
    journal = journal_absences
    doc = await submitted(api)
    as_staff(api, journal, monkeypatch)
    assert (
        await api.client.post(respectful_path(journal), json={"sick_leave_id": doc["id"]})
    ).status_code == 200
    api.provider.has_access.side_effect = lambda user, kind, ident, action: kind != resource
    response = await api.client.post(respectful_path(journal), json={"sick_leave_id": doc["id"]})
    assert response.status_code == 403


async def test_journal_failure_rolls_back_flag_audit_and_event(api, journal_absences, monkeypatch):
    """Откатить признак уважительности и аудит при сбое транзакционной очереди журнала."""
    journal = journal_absences
    doc = await submitted(api)
    as_staff(api, journal, monkeypatch)
    monkeypatch.setattr(
        "app.repositories.attendance_repository.publish",
        AsyncMock(
            side_effect=ApiError(
                503,
                "outbox_unavailable",
                "Очередь недоступна",
            )
        ),
    )
    response = await api.client.post(respectful_path(journal), json={"sick_leave_id": doc["id"]})
    assert response.status_code == 503
    async with api.sessions() as session:
        assert (await session.get(Attendance, journal.marks[0].id)).absence_valid is False
        assert not list(
            await session.scalars(
                select(AuditRecord).where(
                    AuditRecord.entity_id == journal.marks[0].id,
                )
            )
        )


async def test_other_teacher_cannot_confirm_absence(api, journal_absences, monkeypatch):
    """Не дать преподавателю чужой дисциплины записать уважительность даже с широким access."""
    doc = await submitted(api)
    as_staff(api, journal_absences, monkeypatch, actor=uuid4())
    response = await api.client.post(respectful_path(journal_absences), json={"sick_leave_id": doc["id"]})
    assert response.status_code == 403


async def test_unenrolled_student_cannot_be_confirmed(api, journal_absences, monkeypatch):
    """Проверить актуальную принадлежность группе, даже если справка уже привязана."""
    doc = await submitted(api)
    async with api.sessions() as session, session.begin():
        student = await session.get(JournalStudent, api.actor)
        student.group_id = None
    as_staff(api, journal_absences, monkeypatch)
    response = await api.client.post(respectful_path(journal_absences), json={"sick_leave_id": doc["id"]})
    assert response.status_code == 422


async def test_another_students_linked_document_cannot_justify_absence(api, journal_absences, monkeypatch):
    """Отклонить чужое основание даже при ошибочной связи в локальной БД."""
    journal = journal_absences
    async with api.sessions() as session, session.begin():
        doc = SickLeave(
            id=uuid4(),
            student_id=api.other,
            from_date=date(2026, 12, 1),
            to_date=date(2026, 12, 3),
            status="submitted",
            file_id=uuid4(),
            consent_at=datetime.now(UTC),
        )
        session.add(doc)
        await session.flush()
        session.add(SickLeaveLesson(sick_leave_id=doc.id, lesson_id=journal.lessons[0].id))
        doc_id = str(doc.id)
    as_staff(api, journal, monkeypatch)
    response = await api.client.post(respectful_path(journal), json={"sick_leave_id": doc_id})
    assert response.status_code == 409


async def test_statement_lock_is_checked_even_after_success(api, journal_absences, monkeypatch):
    """Запретить повтор после закрытия ведомости без обхода проверки из-за прежнего успеха."""
    journal = journal_absences
    doc = await submitted(api)
    as_staff(api, journal, monkeypatch)
    assert (
        await api.client.post(respectful_path(journal), json={"sick_leave_id": doc["id"]})
    ).status_code == 200
    async with api.sessions() as session, session.begin():
        session.add(
            Statement(
                offering_id=journal.offering, period_id=journal.period, version=1, status="closed", rows=[]
            )
        )
    response = await api.client.post(respectful_path(journal), json={"sick_leave_id": doc["id"]})
    assert response.status_code == 403


@pytest.fixture
async def staff_directory(api, journal_absences, monkeypatch, tmp_path):
    """Настроить реальные файлы назначений двух групп и отдельные личности сотрудников."""
    curator, dean, outsider = uuid4(), uuid4(), uuid4()
    other_group = str(uuid4().int % 10**18)
    path = tmp_path / "recipients.json"
    path.write_text(
        json.dumps(
            {
                "groups": {
                    journal_absences.group: {"curator_ids": [str(curator)], "deanery_ids": [str(dean)]},
                    other_group: {"curator_ids": [str(outsider)], "deanery_ids": []},
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "sick_leave_recipient_bindings_file", str(path))
    async with api.sessions() as session, session.begin():
        session.add(ScheduleGroup(source_id=other_group))
        student = await session.get(JournalStudent, api.other)
        student.group_id = other_group
    try:
        yield SimpleNamespace(
            curator=curator, dean=dean, outsider=outsider, path=path, other_group=other_group
        )
    finally:
        async with api.sessions() as session, session.begin():
            await session.execute(delete(ScheduleGroup).where(ScheduleGroup.source_id == other_group))


def reader(monkeypatch, principal, roles):
    """Выбрать доверенную личность без передачи ролей и назначений через HTTP."""
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User(str(principal), "reader", roles)
    )


@pytest.mark.parametrize("role", ["curator", "deanery"])
async def test_staff_reads_assigned_group_and_downloads_with_audit(
    api,
    journal_absences,
    staff_directory,
    monkeypatch,
    role,
):
    """Выдать куратору или деканату полную карточку своей группы и сохранить аудит файла."""
    doc = await submitted(api)
    principal = staff_directory.curator if role == "curator" else staff_directory.dean
    reader(monkeypatch, principal, (role,))
    response = await api.client.get("/api/v1/sick-leaves?scope=group")
    assert response.status_code == 200, response.text
    assert response.json()["items"][0]["note"] == PAYLOAD["note"]
    assert len(response.json()["items"][0]["lesson_ids"]) == 3
    card = await api.client.get(f"/api/v1/sick-leaves/{doc['id']}?scope=group")
    assert card.status_code == 200 and card.json()["student_id"] == str(api.actor)
    downloaded = await api.client.get(f"/api/v1/sick-leaves/{doc['id']}/file?scope=group")
    assert downloaded.status_code == 200 and downloaded.content == b"%PDF-test123"
    assert downloaded.headers["cache-control"] == "private, no-store"
    assert downloaded.headers["x-content-type-options"] == "nosniff"
    async with api.sessions() as session:
        audit = await session.scalar(
            select(AuditRecord).where(
                AuditRecord.entity_id == UUID(doc["id"]),
                AuditRecord.action == "downloaded",
            )
        )
        assert audit.actor_id == principal and audit.after == {
            "file_id": doc["file_id"],
            "status": "submitted",
        }


async def test_teacher_receives_only_minimal_fields_and_own_lessons(api, journal_absences, monkeypatch):
    """Исключить медицинские поля, чужие занятия и скачивание из области преподавателя."""
    doc = await submitted(api)
    journal = journal_absences
    # Второе занятие связано со справкой, но преподаватель у него другой.
    async with api.sessions() as session, session.begin():
        second = Offering(
            id=uuid4(),
            curriculum_unit_id=uuid4(),
            teacher_id=uuid4(),
            group_id=journal.group,
            period_id=journal.period,
        )
        session.add(second)
        await session.flush()
        lesson = await session.get(Lesson, journal.lessons[1].id)
        lesson.offering_id = second.id
    try:
        reader(monkeypatch, journal.teacher, ("teacher",))
        response = await api.client.get(f"/api/v1/sick-leaves/{doc['id']}?scope=group")
        assert response.status_code == 200, response.text
        assert set(response.json()) == {"id", "from", "to", "status", "lesson_ids"}
        assert set(response.json()["lesson_ids"]) == {str(journal.lessons[i].id) for i in (0, 2)}
        listing = await api.client.get("/api/v1/sick-leaves?scope=group")
        assert set(listing.json()["items"][0]) == {"id", "from", "to", "status", "lesson_ids"}
        assert (await api.client.get(f"/api/v1/sick-leaves/{doc['id']}/file?scope=group")).status_code == 403
        assert api.files.downloads == []
    finally:
        async with api.sessions() as session, session.begin():
            lesson = await session.get(Lesson, journal.lessons[1].id)
            lesson.offering_id = journal.offering
            await session.flush()
            await session.execute(delete(Offering).where(Offering.id == second.id))


@pytest.mark.parametrize("role", ["student", "parent", "methodist", "admin"])
async def test_unrelated_roles_do_not_grant_staff_read(
    api, journal_absences, staff_directory, monkeypatch, role
):
    """Не расширять доступ сотрудников посторонними ролями или одним разрешающим grant."""
    doc = await submitted(api)
    reader(monkeypatch, staff_directory.curator, (role,))
    assert (await api.client.get("/api/v1/sick-leaves?scope=group")).status_code == 403
    assert (await api.client.get(f"/api/v1/sick-leaves/{doc['id']}?scope=group")).status_code == 403
    assert (await api.client.get(f"/api/v1/sick-leaves/{doc['id']}/file?scope=group")).status_code == 403


async def test_other_group_filter_card_and_file_are_forbidden(
    api, journal_absences, staff_directory, monkeypatch
):
    """Отказать в чужой группе и карточке до чтения файла или раскрытия заметки."""
    doc = await submitted(api)
    async with api.sessions() as session, session.begin():
        other = SickLeave(
            id=uuid4(),
            student_id=api.other,
            from_date=date(2026, 12, 1),
            to_date=date(2026, 12, 3),
            status="submitted",
            file_id=uuid4(),
            consent_at=datetime.now(UTC),
            note="Чужая заметка",
        )
        session.add(other)
        other_id = str(other.id)
    reader(monkeypatch, staff_directory.curator, ("curator",))
    listing = (await api.client.get("/api/v1/sick-leaves?scope=group")).json()
    assert [row["id"] for row in listing["items"]] == [doc["id"]]
    assert (
        await api.client.get(
            "/api/v1/sick-leaves", params={"scope": "group", "group_id": staff_directory.other_group}
        )
    ).status_code == 403
    assert (await api.client.get(f"/api/v1/sick-leaves/{other_id}?scope=group")).status_code == 403
    assert (await api.client.get(f"/api/v1/sick-leaves/{other_id}/file?scope=group")).status_code == 403
    assert api.files.downloads == []


@pytest.mark.parametrize("role", ["curator", "deanery"])
async def test_revoked_assignment_is_rechecked_without_restart(
    api, journal_absences, staff_directory, monkeypatch, role
):
    """Применить отзыв назначения на следующем запросе без перезапуска API."""
    doc = await submitted(api)
    principal = staff_directory.curator if role == "curator" else staff_directory.dean
    reader(monkeypatch, principal, (role,))
    card = f"/api/v1/sick-leaves/{doc['id']}?scope=group"
    path = f"/api/v1/sick-leaves/{doc['id']}/file?scope=group"
    assert (await api.client.get(card)).status_code == 200
    assert (await api.client.get(path)).status_code == 200
    staff_directory.path.write_text(
        json.dumps(
            {
                "groups": {
                    journal_absences.group: {"curator_ids": [], "deanery_ids": []},
                }
            }
        ),
        encoding="utf-8",
    )
    assert (await api.client.get(card)).status_code == 403
    assert (await api.client.get(path)).status_code == 403
    assert len(api.files.downloads) == 1


@pytest.mark.parametrize("action", ["sick_leave_read", "sick_leave_download"])
async def test_file_requires_both_current_grants(api, journal_absences, staff_directory, monkeypatch, action):
    """Проверить отдельные разрешения чтения и скачивания перед обращением к файлу."""
    doc = await submitted(api)
    reader(monkeypatch, staff_directory.dean, ("deanery",))
    api.provider.has_access.side_effect = lambda user, kind, identifier, requested: requested != action
    response = await api.client.get(f"/api/v1/sick-leaves/{doc['id']}/file?scope=group")
    assert response.status_code == 403 and api.files.downloads == []


async def test_owner_download_and_foreign_owner_denial(api, monkeypatch):
    """Выдать файл владельцу и отказать другому студенту даже с разрешающим access."""
    doc = await submitted(api)
    path = f"/api/v1/sick-leaves/{doc['id']}/file"
    assert (await api.client.get(path)).status_code == 200
    reader(monkeypatch, api.other, ("student",))
    assert (await api.client.get(path)).status_code == 403
    assert len(api.files.downloads) == 1


@pytest.mark.parametrize("role", ["student", "curator", "teacher"])
async def test_revoked_access_cannot_use_cached_allow(
    api, journal_absences, staff_directory, monkeypatch, role
):
    """Не выдавать файл или менять пропуск по положительному решению до отзыва доступа."""
    doc = await submitted(api)
    principal = {
        "student": api.actor,
        "curator": staff_directory.curator,
        "teacher": journal_absences.teacher,
    }[role]
    reader(monkeypatch, principal, (role,))
    redis = AsyncMock()
    redis.get.return_value = b"true"
    access = AccessClient(api.provider, redis)
    monkeypatch.setitem(app.dependency_overrides, get_access_client, lambda: access)
    if role == "teacher":

        async def request():
            return await api.client.post(respectful_path(journal_absences), json={"sick_leave_id": doc["id"]})
    else:

        async def request():
            suffix = "?scope=group" if role == "curator" else ""
            return await api.client.get(f"/api/v1/sick-leaves/{doc['id']}/file" + suffix)

    assert (await request()).status_code == 200
    api.provider.has_access.return_value = False
    assert (await request()).status_code == 403
    assert len(api.files.downloads) == (0 if role == "teacher" else 1)


@pytest.mark.parametrize("change", ["teacher", "group"])
async def test_teacher_scope_rechecks_offering_assignment(
    api, journal_absences, staff_directory, monkeypatch, change
):
    """Не использовать прежнюю область, если дисциплину передали во время запроса access."""
    doc = await submitted(api)
    reader(monkeypatch, journal_absences.teacher, ("teacher",))

    async def decision(user, resource, ident, action):
        if resource == "offering":
            async with api.sessions() as session, session.begin():
                offering = await session.get(Offering, journal_absences.offering)
                if change == "teacher":
                    offering.teacher_id = uuid4()
                else:
                    offering.group_id = staff_directory.other_group
                    student = await session.get(JournalStudent, api.actor)
                    student.group_id = staff_directory.other_group
        return True

    api.provider.has_access.side_effect = decision
    try:
        response = await api.client.get(f"/api/v1/sick-leaves/{doc['id']}?scope=group")
        assert response.status_code == 403
    finally:
        async with api.sessions() as session, session.begin():
            offering = await session.get(Offering, journal_absences.offering)
            offering.group_id = journal_absences.group
            offering.teacher_id = journal_absences.teacher


async def test_staff_cannot_read_drafts(api, journal_absences, staff_directory, monkeypatch):
    """Сохранить черновики в личной области владельца."""
    doc = await create(api)
    reader(monkeypatch, staff_directory.curator, ("curator",))
    assert (await api.client.get("/api/v1/sick-leaves?scope=group")).json()["items"] == []
    assert (await api.client.get(f"/api/v1/sick-leaves/{doc['id']}?scope=group")).status_code == 403
    assert (await api.client.get(f"/api/v1/sick-leaves/{doc['id']}/file?scope=group")).status_code == 403


async def test_pagination_applies_scope_before_limit(api, journal_absences, staff_directory, monkeypatch):
    """Получить все разрешённые карточки без потерь и повторов между страницами."""
    docs = [await submitted(api) for _ in range(3)]
    reader(monkeypatch, staff_directory.curator, ("curator",))
    first = (await api.client.get("/api/v1/sick-leaves?scope=group&limit=2")).json()
    second = (
        await api.client.get(
            "/api/v1/sick-leaves", params={"scope": "group", "limit": 2, "cursor": first["next_cursor"]}
        )
    ).json()
    assert {row["id"] for row in first["items"] + second["items"]} == {doc["id"] for doc in docs}
    assert second["next_cursor"] is None


@pytest.mark.parametrize("kind", ["group", "offering"])
async def test_teacher_resource_grants_are_mandatory(api, journal_absences, monkeypatch, kind):
    """Требовать одновременно grants дисциплины и группы при ограниченном чтении."""
    doc = await submitted(api)
    reader(monkeypatch, journal_absences.teacher, ("teacher",))
    api.provider.has_access.side_effect = lambda user, resource, ident, action: resource != kind
    assert (await api.client.get(f"/api/v1/sick-leaves/{doc['id']}?scope=group")).status_code == 403


async def test_missing_staff_directory_cannot_open_access(
    api, journal_absences, staff_directory, monkeypatch
):
    """Не выдавать карточку при отсутствии обязательного источника назначений."""
    doc = await submitted(api)
    reader(monkeypatch, staff_directory.curator, ("curator",))
    monkeypatch.setattr(settings, "sick_leave_recipient_bindings_file", "")
    assert (await api.client.get(f"/api/v1/sick-leaves/{doc['id']}?scope=group")).status_code == 503
    assert api.files.downloads == []


async def test_file_storage_failure_does_not_create_success_audit(api, monkeypatch):
    """Не фиксировать успешное скачивание, если файл не был прочитан."""
    doc = await submitted(api)
    monkeypatch.setattr(
        api.files,
        "download",
        AsyncMock(
            side_effect=ApiError(
                503,
                "sick_leave_files_unavailable",
                "Хранилище недоступно",
            )
        ),
    )
    response = await api.client.get(f"/api/v1/sick-leaves/{doc['id']}/file")
    assert response.status_code == 503
    async with api.sessions() as session:
        assert not list(
            await session.scalars(
                select(AuditRecord).where(
                    AuditRecord.entity_id == UUID(doc["id"]),
                    AuditRecord.action == "downloaded",
                )
            )
        )


async def test_audit_failure_never_returns_file_bytes(api, monkeypatch):
    """Не вернуть байты клиенту, если обязательный аудит скачивания не сохранился."""
    doc = await submitted(api)
    from sqlalchemy.ext.asyncio import AsyncSession

    original_flush = AsyncSession.flush

    async def failed_flush(session, *args, **kwargs):
        if any(isinstance(row, AuditRecord) and row.action == "downloaded" for row in session.new):
            raise ApiError(503, "audit_unavailable", "Аудит недоступен")
        await original_flush(session, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "flush", failed_flush)
    response = await api.client.get(f"/api/v1/sick-leaves/{doc['id']}/file")
    assert response.status_code == 503 and b"%PDF-" not in response.content
    async with api.sessions() as session:
        assert not list(
            await session.scalars(
                select(AuditRecord).where(
                    AuditRecord.entity_id == UUID(doc["id"]),
                    AuditRecord.action == "downloaded",
                )
            )
        )
