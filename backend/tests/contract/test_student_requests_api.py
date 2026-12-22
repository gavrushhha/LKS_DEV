"""HTTP-сценарий заявок с заменяемым хранилищем и источником прав."""

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call
from uuid import uuid4

import pytest
import yaml
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.core.deps import User, get_current_user
from app.core.errors import ApiError
from app.core.student_request_deps import get_student_request_service
from app.integrations.access import AccessClient
from app.main import app
from app.models.student_requests import RequestAttachment, RequestTemplate, StudentRequest
from app.services.student_requests import StudentRequestService


class MemoryRepository:
    """Тестовая замена репозитория и сессии с синтетическими данными."""

    def __init__(self) -> None:
        self.session = self
        self.items = {}
        self.files = {}
        self.events = []
        self.template_value = RequestTemplate(
            id=uuid4(),
            code="study",
            version=1,
            title="Справка",
            kind="study_certificate",
            fields={
                "fields": [
                    {"name": "delivery", "type": "string", "required": True},
                    {"name": "pickup_location", "type": "string"},
                ]
            },
            is_active=True,
        )

    async def template(self, item_id):
        return self.template_value if item_id == self.template_value.id else None

    async def templates(self):
        return [self.template_value]

    async def request(self, item_id, *, lock=False):
        return self.items.get(item_id)

    async def attachments(self, item_id):
        return [item for item in self.files.values() if item.request_id == item_id]

    async def attachment(self, item_id, attachment_id):
        return next((item for item in await self.attachments(item_id) if item.id == attachment_id), None)

    def add(self, item):
        if isinstance(item, StudentRequest):
            item.created_at = item.updated_at = datetime.now(UTC)
            self.items[item.id] = item
        elif isinstance(item, RequestAttachment):
            self.files[item.id] = item

    def add_all(self, events):
        self.events.extend(events)

    async def commit(self):
        pass

    async def refresh(self, item):
        pass

    async def rollback(self):
        pass


@pytest.mark.contract
async def test_certificate_workflow_and_access(client):
    repo = MemoryRepository()
    access = type("Access", (), {"has_access": AsyncMock(return_value=True)})()
    service = StudentRequestService(repo, access)
    student = User(id=str(uuid4()), login="student", roles=("student",), schedule_group_ids=("group-a",))
    staff = User(id=str(uuid4()), login="staff", roles=("methodist",))
    current = [student]
    app.dependency_overrides[get_current_user] = lambda: current[0]
    app.dependency_overrides[get_student_request_service] = lambda: service
    try:
        created = await client.post(
            "/api/v1/certificates/study",
            json={
                "template_id": str(repo.template_value.id),
                "delivery": "paper",
                "pickup_location": "Офис",
            },
        )
        assert created.status_code == 201, created.text
        assert created.json()["student_id"] == student.id
        item_id = created.json()["id"]
        sent = await client.post(f"/api/v1/student-requests/{item_id}/submit")
        assert sent.status_code == 200 and sent.json()["status"] == "accepted"
        current[0] = User(id=str(uuid4()), login="other", roles=("student",))
        assert (await client.get(f"/api/v1/student-requests/{item_id}")).status_code == 403
        current[0] = staff
        for state in ("in_progress", "ready", "issued"):
            response = await client.post(
                f"/api/v1/student-requests/{item_id}/transition", json={"status": state}
            )
            assert response.status_code == 200, response.text
        assert [event.event_type for event in repo.events] == [
            "request.submitted",
            "request.status_changed",
            "request.status_changed",
            "request.status_changed",
        ]
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_student_request_service, None)


@pytest.mark.parametrize("kind", ["study_certificate", "generic"])
@pytest.mark.contract
async def test_electronic_result_requires_file_and_checks_access(client, synthetic_pdf, kind):
    repo = MemoryRepository()
    repo.template_value.kind = kind
    access = type("Access", (), {"has_access": AsyncMock(return_value=True)})()
    service = StudentRequestService(repo, access)
    student = User(id=str(uuid4()), login="student", roles=("student",), schedule_group_ids=("group-a",))
    staff = User(id=str(uuid4()), login="staff", roles=("methodist",))
    current = [student]
    storage = type(
        "Storage",
        (),
        {"put": AsyncMock(), "get": AsyncMock(return_value=synthetic_pdf), "delete": AsyncMock()},
    )()
    app.state.statement_files = storage
    app.dependency_overrides[get_current_user] = lambda: current[0]
    app.dependency_overrides[get_student_request_service] = lambda: service
    try:
        template_id = str(repo.template_value.id)
        if kind == "study_certificate":
            response = await client.post(
                "/api/v1/certificates/study", json={"template_id": template_id, "delivery": "electronic"}
            )
        else:
            response = await client.post(
                "/api/v1/student-requests",
                json={"template_id": template_id, "answers": {"delivery": "paper"}},
            )
        assert response.status_code == 201
        item_id = response.json()["id"]
        assert (await client.post(f"/api/v1/student-requests/{item_id}/submit")).status_code == 200
        current[0] = staff
        transition = f"/api/v1/student-requests/{item_id}/transition"
        assert (await client.post(transition, json={"status": "in_progress"})).status_code == 200
        without_file = await client.post(transition, json={"status": "ready"})
        assert without_file.status_code == 409
        assert without_file.json()["code"] == "request_result_required"
        upload = await client.post(
            f"/api/v1/student-requests/{item_id}/attachments",
            content=synthetic_pdf,
            headers={"Content-Type": "application/pdf"},
        )
        assert upload.status_code == 201, upload.text
        assert (await client.post(transition, json={"status": "ready"})).status_code == 200
        current[0] = student
        file_url = f"/api/v1/student-requests/{item_id}/attachments/{upload.json()['id']}"
        result = await client.get(file_url)
        assert result.status_code == 200
        assert result.headers["content-type"] == "application/pdf"
        assert result.content == synthetic_pdf
        current[0] = staff
        issued = await client.post(transition, json={"status": "issued"})
        assert issued.status_code == 200
        assert issued.json()["status"] == "issued"
        current[0] = User(id=str(uuid4()), login="other", roles=("student",))
        assert (await client.get(file_url)).status_code == 403
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_student_request_service, None)


@pytest.mark.contract
async def test_ready_generic_request_without_pdf_cannot_be_issued(client, monkeypatch):
    """Отклонить выдачу сохранённой общей заявки, ошибочно отмеченной готовой без PDF."""
    repo = MemoryRepository()
    repo.template_value.kind = "generic"
    item = StudentRequest(
        id=uuid4(),
        template_id=repo.template_value.id,
        student_id=uuid4(),
        scope_id="group-a",
        status="ready",
        template_snapshot={"kind": repo.template_value.kind},
        answers={"delivery": "paper"},
    )
    repo.add(item)
    staff = User(id=str(uuid4()), login="staff", roles=("methodist",))
    provider = MagicMock(has_access=AsyncMock(return_value=True))
    service = StudentRequestService(repo, AccessClient(provider))
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: staff)
    monkeypatch.setitem(app.dependency_overrides, get_student_request_service, lambda: service)

    result = await client.post(f"/api/v1/student-requests/{item.id}/transition", json={"status": "issued"})

    assert result.status_code == 409
    assert result.json()["code"] == "request_result_required"
    assert repo.items[item.id].status == "ready"
    assert repo.events == []


@pytest.mark.parametrize("role", ["student", "methodist"])
@pytest.mark.parametrize(
    ("decision", "status", "code"),
    [(False, 403, "insufficient_scope"), (TimeoutError(), 503, "access_unavailable")],
)
@pytest.mark.contract
async def test_result_download_requires_current_permission(client, monkeypatch, role, decision, status, code):
    """Проверить отказ в выдаче при изменении решения или недоступности провайдера."""
    repo = MemoryRepository()
    owner_id = uuid4()
    item = StudentRequest(
        id=uuid4(),
        template_id=repo.template_value.id,
        student_id=owner_id,
        scope_id="group-a",
        status="ready",
        template_snapshot={},
        answers={},
    )
    repo.add(item)
    attachment = RequestAttachment(
        id=uuid4(),
        request_id=item.id,
        object_key="synthetic.pdf",
        filename="document.pdf",
        media_type="application/pdf",
        size=1,
    )
    repo.add(attachment)
    user = User(id=str(owner_id if role == "student" else uuid4()), login="synthetic", roles=(role,))
    resource_id = str(item.id) if role == "student" else item.scope_id
    provider = MagicMock(has_access=AsyncMock(side_effect=[True, decision]))
    cache = MagicMock(get=AsyncMock(side_effect=[None, "true"]), set=AsyncMock())
    service = StudentRequestService(repo, AccessClient(provider, cache))
    storage = MagicMock(get=AsyncMock())
    monkeypatch.setattr(app.state, "statement_files", storage, raising=False)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    monkeypatch.setitem(app.dependency_overrides, get_student_request_service, lambda: service)

    request_url = f"/api/v1/student-requests/{item.id}"
    assert (await client.get(request_url)).status_code == 200
    assert cache.set.await_args.args[1] == "true"

    result = await client.get(f"{request_url}/attachments/{attachment.id}")
    assert result.status_code == status
    assert result.json()["code"] == code
    assert provider.has_access.await_args_list == [call(user.id, "student_request", resource_id, "read")] * 2
    cache.get.assert_awaited_once()
    storage.get.assert_not_awaited()


@pytest.mark.contract
async def test_rolled_back_integrity_error_cleans_uploaded_file(client, synthetic_pdf):
    repo = MemoryRepository()
    student_id = uuid4()
    request_id = uuid4()
    item = StudentRequest(
        id=request_id,
        template_id=repo.template_value.id,
        student_id=student_id,
        scope_id="group-a",
        status="in_progress",
        template_snapshot={},
        answers={},
    )
    repo.items[item.id] = item
    repo.commit = AsyncMock(side_effect=IntegrityError(None, None, Exception("synthetic")))
    access = type("Access", (), {"has_access": AsyncMock(return_value=True)})()
    service = StudentRequestService(repo, access)
    staff = User(id=str(uuid4()), login="staff", roles=("methodist",))
    storage = type("Storage", (), {"put": AsyncMock(), "delete": AsyncMock()})()
    app.state.statement_files = storage
    app.dependency_overrides[get_current_user] = lambda: staff
    app.dependency_overrides[get_student_request_service] = lambda: service
    try:
        response = await client.post(
            f"/api/v1/student-requests/{request_id}/attachments",
            content=synthetic_pdf,
            headers={"Content-Type": "application/pdf"},
        )
        assert response.status_code == 500
        storage.delete.assert_awaited_once_with(storage.put.await_args.args[0])
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_student_request_service, None)


@pytest.mark.parametrize("role", ["teacher", "student"])
@pytest.mark.contract
async def test_unauthorized_user_cannot_probe_study_template(client, role):
    repo = MemoryRepository()
    repo.template = AsyncMock(side_effect=repo.template)
    service = StudentRequestService(repo, type("Access", (), {"has_access": AsyncMock(return_value=False)})())
    user = User(id=str(uuid4()), login="synthetic", roles=(role,))
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_student_request_service] = lambda: service
    try:
        for template_id in (repo.template_value.id, uuid4()):
            response = await client.post(
                "/api/v1/certificates/study",
                json={"template_id": str(template_id), "delivery": "electronic"},
            )
            assert response.status_code == 403
        repo.template.assert_not_awaited()
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_student_request_service, None)


@pytest.mark.parametrize(
    ("media_type", "status", "code"),
    [("application/pdf", 422, "invalid_file"), ("application/octet-stream", 415, "unsupported_media_type")],
)
@pytest.mark.contract
async def test_upload_rejects_invalid_file_before_storage(client, media_type, status, code):
    repo = MemoryRepository()
    item = StudentRequest(
        id=uuid4(),
        template_id=repo.template_value.id,
        student_id=uuid4(),
        scope_id="group-a",
        status="in_progress",
        template_snapshot={},
        answers={},
    )
    repo.items[item.id] = item
    access = type("Access", (), {"has_access": AsyncMock(return_value=True)})()
    service = StudentRequestService(repo, access)
    staff = User(id=str(uuid4()), login="staff", roles=("methodist",))
    storage = type("Storage", (), {"put": AsyncMock(), "delete": AsyncMock()})()
    app.state.statement_files = storage
    app.dependency_overrides[get_current_user] = lambda: staff
    app.dependency_overrides[get_student_request_service] = lambda: service
    try:
        response = await client.post(
            f"/api/v1/student-requests/{item.id}/attachments",
            content=b"%PDF-test",
            headers={"Content-Type": media_type},
        )
        assert response.status_code == status and response.json()["code"] == code
        storage.put.assert_not_awaited()
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_student_request_service, None)


@pytest.mark.contract
async def test_failed_metadata_add_cleans_uploaded_file(client, synthetic_pdf):
    repo = MemoryRepository()
    item = StudentRequest(
        id=uuid4(),
        template_id=repo.template_value.id,
        student_id=uuid4(),
        scope_id="group-a",
        status="in_progress",
        template_snapshot={},
        answers={},
    )
    repo.items[item.id] = item
    repo.add = MagicMock(side_effect=RuntimeError("synthetic"))
    access = type("Access", (), {"has_access": AsyncMock(return_value=True)})()
    service = StudentRequestService(repo, access)
    staff = User(id=str(uuid4()), login="staff", roles=("methodist",))
    storage = type("Storage", (), {"put": AsyncMock(), "delete": AsyncMock()})()
    app.state.statement_files = storage
    app.dependency_overrides[get_current_user] = lambda: staff
    app.dependency_overrides[get_student_request_service] = lambda: service
    try:
        response = await client.post(
            f"/api/v1/student-requests/{item.id}/attachments",
            content=synthetic_pdf,
            headers={"Content-Type": "application/pdf"},
        )
        assert response.status_code == 500
        storage.delete.assert_awaited_once_with(storage.put.await_args.args[0])
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_student_request_service, None)


@pytest.mark.contract
async def test_uncertain_commit_does_not_delete_result(client, synthetic_pdf):
    repo = MemoryRepository()
    item = StudentRequest(
        id=uuid4(),
        template_id=repo.template_value.id,
        student_id=uuid4(),
        scope_id="group-a",
        status="in_progress",
        template_snapshot={},
        answers={},
    )
    repo.items[item.id] = item
    repo.commit = AsyncMock(side_effect=RuntimeError("synthetic commit error"))
    access = type("Access", (), {"has_access": AsyncMock(return_value=True)})()
    service = StudentRequestService(repo, access)
    staff = User(id=str(uuid4()), login="staff", roles=("methodist",))
    storage = type("Storage", (), {"put": AsyncMock(), "delete": AsyncMock()})()
    app.state.statement_files = storage
    app.dependency_overrides[get_current_user] = lambda: staff
    app.dependency_overrides[get_student_request_service] = lambda: service
    try:
        response = await client.post(
            f"/api/v1/student-requests/{item.id}/attachments",
            content=synthetic_pdf,
            headers={"Content-Type": "application/pdf"},
        )
        assert response.status_code == 500
        storage.delete.assert_not_awaited()
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_student_request_service, None)


@pytest.mark.contract
def test_request_openapi_responses_match_both_contracts() -> None:
    root = Path(__file__).resolve().parents[3]
    specs = [
        root / "backend/openapi/openapi.yaml",
        root / "docs/api/ЛКС_этап1_расписание_журнал.openapi.yaml",
    ]
    expected = app.openapi()["paths"]
    download = expected["/api/v1/student-requests/{request_id}/attachments/{attachment_id}"]["get"]
    assert download["responses"]["200"]["content"] == {
        "application/pdf": {"schema": {"type": "string", "format": "binary"}}
    }
    prefixes = ("/api/v1/request-templates", "/api/v1/student-requests", "/api/v1/certificates/study")
    for spec in specs:
        contract = yaml.safe_load(spec.read_text(encoding="utf-8"))["paths"]
        for path, methods in expected.items():
            if path.startswith(prefixes):
                for method, operation in methods.items():
                    assert contract[path][method]["responses"] == operation["responses"]


@pytest.mark.parametrize("cleanup_fails", [False, True])
@pytest.mark.contract
async def test_storage_failure_is_reported_and_cleanup_attempted(client, synthetic_pdf, cleanup_fails):
    repo = MemoryRepository()
    item = StudentRequest(
        id=uuid4(),
        template_id=repo.template_value.id,
        student_id=uuid4(),
        scope_id="group-a",
        status="in_progress",
        template_snapshot={},
        answers={},
    )
    repo.items[item.id] = item
    access = type("Access", (), {"has_access": AsyncMock(return_value=True)})()
    staff = User(id=str(uuid4()), login="staff", roles=("methodist",))
    storage = type(
        "Storage",
        (),
        {
            "put": AsyncMock(side_effect=ApiError(503, "store_unavailable", "Хранилище недоступно")),
            "delete": AsyncMock(side_effect=RuntimeError("synthetic") if cleanup_fails else None),
        },
    )()
    app.state.statement_files = storage
    app.dependency_overrides[get_current_user] = lambda: staff
    app.dependency_overrides[get_student_request_service] = lambda: StudentRequestService(repo, access)
    try:
        response = await client.post(
            f"/api/v1/student-requests/{item.id}/attachments",
            content=synthetic_pdf,
            headers={"Content-Type": "application/pdf"},
        )
        assert response.status_code == 503
        assert response.json()["code"] == "store_unavailable"
        assert not repo.files
        storage.delete.assert_awaited_once()
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_student_request_service, None)


@pytest.mark.contract
async def test_upload_enforces_limit_before_storage(client, monkeypatch):
    repo = MemoryRepository()
    item = StudentRequest(
        id=uuid4(),
        template_id=repo.template_value.id,
        student_id=uuid4(),
        scope_id="group-a",
        status="in_progress",
        template_snapshot={},
        answers={},
    )
    repo.items[item.id] = item
    access = type("Access", (), {"has_access": AsyncMock(return_value=True)})()
    staff = User(id=str(uuid4()), login="staff", roles=("methodist",))
    storage = type("Storage", (), {"put": AsyncMock(), "delete": AsyncMock()})()
    monkeypatch.setattr("app.api.v1.student_requests.MAX_FILE_BYTES", 4)
    app.state.statement_files = storage
    app.dependency_overrides[get_current_user] = lambda: staff
    app.dependency_overrides[get_student_request_service] = lambda: StudentRequestService(repo, access)
    try:
        response = await client.post(
            f"/api/v1/student-requests/{item.id}/attachments",
            content=b"%PDF-test",
            headers={"Content-Type": "application/pdf"},
        )
        assert response.status_code == 413 and response.json()["code"] == "file_too_large"
        storage.put.assert_not_awaited()
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_student_request_service, None)


@pytest.mark.parametrize("enabled,expected_status", [(False, 503), (True, 200)])
@pytest.mark.contract
async def test_edo_flag_exposes_only_stub(client, monkeypatch, enabled, expected_status):
    repo = MemoryRepository()
    item = StudentRequest(
        id=uuid4(),
        template_id=repo.template_value.id,
        student_id=uuid4(),
        scope_id="group-a",
        status="accepted",
        template_snapshot={},
        answers={},
    )
    repo.items[item.id] = item
    access = type("Access", (), {"has_access": AsyncMock(return_value=True)})()
    staff = User(id=str(uuid4()), login="staff", roles=("methodist",))
    monkeypatch.setattr(settings, "request_edo_enabled", enabled)
    app.dependency_overrides[get_current_user] = lambda: staff
    app.dependency_overrides[get_student_request_service] = lambda: StudentRequestService(repo, access)
    try:
        response = await client.post(f"/api/v1/student-requests/{item.id}/edo")
        assert response.status_code == expected_status
        assert response.json()["status" if enabled else "code"] == (
            "stub_not_sent" if enabled else "request_edo_disabled"
        )
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_student_request_service, None)
