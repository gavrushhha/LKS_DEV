"""Проверки последовательного согласования через API и настоящую PostgreSQL."""

import asyncio
import json
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from test_teacher_docs_api_postgres import DOC, ROOT
from test_teacher_docs_api_postgres import api as api
from test_teacher_docs_api_postgres import docs_dsn as docs_dsn

from app.core.config import settings
from app.core.deps import User, get_current_user
from app.core.errors import ApiError
from app.main import app
from app.models.journal import AuditRecord
from app.models.outbox import OutboxEvent
from app.models.teacher_docs import DocApprovalTask, DocAttachment, DocItem, DocRouteStep

pytestmark = pytest.mark.integration


def _identity(monkeypatch, user_id, roles=("methodist",)):
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: User(str(user_id), "test", roles))


async def _start(api, count=3):
    response = await api.client.post(ROOT, json=DOC)
    assert response.status_code == 201, response.text
    doc = response.json()
    users = [uuid4() for _ in range(count)]
    body = {"steps": [{"assignee_user_id": str(user)} for user in users]}
    response = await api.client.post(f"{ROOT}/{doc['id']}/route", json=body)
    assert response.status_code == 200, response.text
    return doc, users, body, response.json()


async def _state(api, doc):
    async with api.sessions() as session:
        doc_id = UUID(doc["id"])
        stored = await session.get(DocItem, doc_id)
        steps = list(await session.scalars(select(DocRouteStep).where(DocRouteStep.doc_id == doc_id)))
        tasks = list(await session.scalars(select(DocApprovalTask).where(DocApprovalTask.doc_id == doc_id)))
        audits = list(await session.scalars(select(AuditRecord).where(AuditRecord.entity_id == doc_id)))
        events = list(await session.scalars(select(OutboxEvent).where(OutboxEvent.subject == str(doc_id))))
        return stored.status, steps, tasks, audits, events


@pytest.mark.parametrize("count", [2, 3])
async def test_linear_approval_creates_only_current_task(api, monkeypatch, count):
    """Пройти два или три шага, создавая следующую задачу только после одобрения."""
    doc, users, body, route = await _start(api, count)
    assert route["status"] == "in_review"
    assert [step["order"] for step in route["steps"]] == list(range(1, count + 1))
    assert [step["task"] is not None for step in route["steps"]] == [True] + [False] * (count - 1)
    task_id = route["steps"][0]["task"]["id"]
    first_decision_path = f"{ROOT}/tasks/{task_id}/approve"
    first_result = None
    for index, user in enumerate(users):
        _identity(monkeypatch, user)
        response = await api.client.post(f"{ROOT}/tasks/{task_id}/approve")
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["task"]["status"] == "approved"
        assert result["status"] == ("approved" if index == count - 1 else "in_review")
        assert response.headers["cache-control"] == "private, no-store"
        task_id = result["next_task_id"]
        state = await _state(api, doc)
        assert len(state[2]) == min(index + 2, count)
        assert sum(task.status == "pending" for task in state[2]) == (index < count - 1)
        if index == 0:
            first_result = result
            assert (
                next(task for task in state[2] if str(task.id) == result["task"]["id"]).decision_result
                == result
            )
        else:
            _identity(monkeypatch, users[0])
            repeated = await api.client.post(first_decision_path)
            assert repeated.status_code == 200 and repeated.json() == first_result
    assert task_id is None
    _identity(monkeypatch, api.actor, ("teacher",))
    final = await api.client.get(f"{ROOT}/{doc['id']}/route")
    assert final.status_code == 200 and final.json()["status"] == "approved"
    assert all(step["task"]["status"] == "approved" for step in final.json()["steps"])
    replay = await api.client.post(f"{ROOT}/{doc['id']}/route", json=body)
    assert replay.status_code == 200 and replay.json() == final.json()
    state = await _state(api, doc)
    assert len(state[3]) == len(state[4]) == count + 2
    assert all("title" not in str(audit.after) for audit in state[3])
    assert len([audit for audit in state[3] if "task_id" in audit.after]) == count


@pytest.mark.parametrize("reject_at", [0, 1, 2])
async def test_rejection_stops_route_and_cannot_restart(api, monkeypatch, reject_at):
    """Завершить маршрут отказом на любом шаге без создания будущих задач."""
    doc, users, body, route = await _start(api)
    task_id = route["steps"][0]["task"]["id"]
    for index in range(reject_at + 1):
        _identity(monkeypatch, users[index])
        action = "reject" if index == reject_at else "approve"
        response = await api.client.post(f"{ROOT}/tasks/{task_id}/{action}")
        assert response.status_code == 200, response.text
        decided = task_id
        task_id = response.json()["next_task_id"]
    assert task_id is None and response.json()["status"] == "rejected"
    assert (await api.client.post(f"{ROOT}/tasks/{decided}/reject")).status_code == 200
    assert (await api.client.post(f"{ROOT}/tasks/{decided}/approve")).status_code == 409
    _identity(monkeypatch, api.actor, ("teacher",))
    assert (await api.client.post(f"{ROOT}/{doc['id']}/route", json=body)).json()["status"] == "rejected"
    changed = {"steps": [{"assignee_user_id": str(uuid4())}]}
    assert (await api.client.post(f"{ROOT}/{doc['id']}/route", json=changed)).status_code == 409
    state = await _state(api, doc)
    assert len(state[2]) == reject_at + 1
    assert len(state[3]) == len(state[4]) == reject_at + 3


async def test_parallel_start_and_repeated_decision_are_once_only(api, monkeypatch):
    """Сериализовать конкурентные запуски и повторы одобрения без лишних событий."""
    doc = (await api.client.post(ROOT, json=DOC)).json()
    users = [uuid4(), uuid4()]
    body = {"steps": [{"assignee_user_id": str(user)} for user in users]}
    responses = await asyncio.gather(
        *[api.client.post(f"{ROOT}/{doc['id']}/route", json=body) for _ in range(3)]
    )
    assert all(response.status_code == 200 for response in responses)
    assert all(response.json() == responses[0].json() for response in responses)
    task = responses[0].json()["steps"][0]["task"]["id"]
    _identity(monkeypatch, users[0])
    responses = await asyncio.gather(*[api.client.post(f"{ROOT}/tasks/{task}/approve") for _ in range(3)])
    assert all(response.status_code == 200 for response in responses)
    assert len({response.json()["next_task_id"] for response in responses}) == 1
    state = await _state(api, doc)
    assert len(state[1]) == len(state[2]) == 2
    assert len(state[3]) == len(state[4]) == 3


async def test_parallel_opposite_decisions_have_one_winner(api, monkeypatch):
    """Зафиксировать только одно решение при одновременном одобрении и отказе."""
    doc, users, _, route = await _start(api)
    task = route["steps"][0]["task"]["id"]
    _identity(monkeypatch, users[0])
    responses = await asyncio.gather(
        api.client.post(f"{ROOT}/tasks/{task}/approve"), api.client.post(f"{ROOT}/tasks/{task}/reject")
    )
    assert sorted(response.status_code for response in responses) == [200, 409]
    state = await _state(api, doc)
    assert len(state[3]) == len(state[4]) == 3
    assert len(state[2]) == (1 if state[0] == "rejected" else 2)


@pytest.mark.parametrize("roles", [("teacher",), ("admin",), ("methodist",)])
async def test_foreign_task_is_422_without_implicit_role_bypass(api, monkeypatch, roles):
    """Не разрешить решение чужой задачи даже администратору и владельцу."""
    doc, _, _, route = await _start(api)
    task = route["steps"][0]["task"]["id"]
    _identity(monkeypatch, api.actor, roles)
    for action in ("approve", "reject"):
        response = await api.client.post(f"{ROOT}/tasks/{task}/{action}")
        assert response.status_code == 422 and response.json()["code"] == "doc_task_not_assigned"
    assert len((await _state(api, doc))[2]) == 1


@pytest.mark.parametrize("action", ["approve", "reject"])
async def test_decision_requires_fresh_explicit_grant_including_replays(api, monkeypatch, action):
    """Повторно запросить право по документу перед решением и его повтором."""
    doc, users, _, route = await _start(api)
    task = route["steps"][0]["task"]["id"]
    _identity(monkeypatch, users[0])
    api.provider.has_access.return_value = False
    assert (await api.client.post(f"{ROOT}/tasks/{task}/{action}")).status_code == 403
    api.provider.has_access.assert_awaited_with(str(users[0]), "teacher_doc", doc["id"], f"doc_{action}")
    api.provider.has_access.return_value = True
    assert (await api.client.post(f"{ROOT}/tasks/{task}/{action}")).status_code == 200
    api.provider.has_access.return_value = False
    assert (await api.client.post(f"{ROOT}/tasks/{task}/{action}")).status_code == 403
    state = await _state(api, doc)
    assert len(state[3]) == len(state[4]) == 3


async def test_start_requires_submit_and_owner_and_route_read_requires_read(api, monkeypatch):
    """Проверить отдельные разрешения запуска и чтения и область владельца."""
    doc = (await api.client.post(ROOT, json=DOC)).json()
    body = {"steps": [{"assignee_user_id": str(uuid4())}]}
    api.provider.has_access.return_value = False
    assert (await api.client.post(f"{ROOT}/{doc['id']}/route", json=body)).status_code == 403
    api.provider.has_access.assert_awaited_with(str(api.actor), "teacher", str(api.actor), "doc_submit")
    assert (await api.client.get(f"{ROOT}/{doc['id']}/route")).status_code == 403
    api.provider.has_access.return_value = True
    _identity(monkeypatch, api.other, ("teacher", "admin"))
    assert (await api.client.post(f"{ROOT}/{doc['id']}/route", json=body)).status_code == 403
    assert (await api.client.get(f"{ROOT}/{doc['id']}/route")).status_code == 403
    state = await _state(api, doc)
    assert state[0] == "draft" and not state[1] and not state[2]


@pytest.mark.parametrize("initial_read", [False, True])
async def test_start_and_replay_limit_response_to_current_read_grant(api, initial_read):
    """Вернуть квитанцию при отсутствии или отзыве права чтения без повторных изменений."""
    doc = (await api.client.post(ROOT, json=DOC)).json()
    path = f"{ROOT}/{doc['id']}/route"
    body = {"steps": [{"assignee_user_id": str(uuid4())}]}
    receipt = {"doc_id": doc["id"], "route_started": True}
    allowed = {"doc_submit", "doc_read"} if initial_read else {"doc_submit"}
    api.provider.has_access.side_effect = lambda _, __, ___, action: action in allowed

    started = await api.client.post(path, json=body)
    assert started.status_code == 200, started.text
    if initial_read:
        readable = await api.client.get(path)
        assert readable.status_code == 200 and readable.json() == started.json()
    else:
        assert started.json() == receipt

    allowed.discard("doc_read")
    repeated = await api.client.post(path, json=body)
    assert repeated.status_code == 200 and repeated.json() == receipt
    assert (await api.client.get(path)).status_code == 403
    changed = {"steps": [{"assignee_user_id": str(uuid4())}]}
    assert (await api.client.post(path, json=changed)).status_code == 409
    allowed.add("doc_read")
    full = await api.client.post(path, json=body)
    assert full.status_code == 200 and full.json()["steps"][0]["task"]["status"] == "pending"
    if initial_read:
        assert full.json() == started.json()
    state = await _state(api, doc)
    assert state[0] == "in_review" and len(state[1]) == len(state[2]) == 1
    assert len(state[3]) == len(state[4]) == 2


async def test_role_assignment_is_snapshotted_but_role_must_remain(api, monkeypatch, tmp_path):
    """Зафиксировать назначение при запуске и проверять актуальную роль при решении."""
    doc = (await api.client.post(ROOT, json=DOC)).json()
    first, second, replacement = uuid4(), uuid4(), uuid4()
    path = tmp_path / "assignees.json"
    path.write_text(json.dumps({"owners": {str(api.actor): {"methodist": [str(second)]}}}))
    monkeypatch.setattr(settings, "teacher_docs_assignees_file", str(path))
    body = {"steps": [{"assignee_user_id": str(first)}, {"assignee_role": "methodist"}]}
    response = await api.client.post(f"{ROOT}/{doc['id']}/route", json=body)
    assert response.status_code == 200, response.text
    route = response.json()
    assert route["steps"][1]["assignee_user_id"] == str(second)
    path.write_text(json.dumps({"owners": {str(api.actor): {"methodist": [str(replacement)]}}}))
    _identity(monkeypatch, first)
    response = await api.client.post(f"{ROOT}/tasks/{route['steps'][0]['task']['id']}/approve")
    task = response.json()["next_task_id"]
    _identity(monkeypatch, replacement)
    assert (await api.client.post(f"{ROOT}/tasks/{task}/approve")).status_code == 422
    _identity(monkeypatch, second, ("teacher",))
    assert (await api.client.post(f"{ROOT}/tasks/{task}/approve")).status_code == 403
    _identity(monkeypatch, second)
    assert (await api.client.get(f"{ROOT}/{doc['id']}")).status_code == 403
    assert (await api.client.get(f"{ROOT}/{doc['id']}/route")).status_code == 403
    response = await api.client.post(f"{ROOT}/tasks/{task}/approve")
    assert response.status_code == 200 and response.json()["status"] == "approved"


@pytest.mark.parametrize("case", ["missing", "empty", "ambiguous", "self", "direct_self"])
async def test_invalid_assignments_leave_no_partial_route(api, monkeypatch, tmp_path, case):
    """Отклонить неразрешимые и собственные назначения до сохранения всех шагов."""
    doc = (await api.client.post(ROOT, json=DOC)).json()
    path = tmp_path / "bindings.json"
    users = [] if case == "empty" else [str(api.actor)] if case == "self" else [str(uuid4()), str(uuid4())]
    if case != "missing":
        path.write_text(json.dumps({"owners": {str(api.actor): {"methodist": users}}}))
    monkeypatch.setattr(settings, "teacher_docs_assignees_file", str(path))
    body = {"steps": [{"assignee_user_id": str(uuid4())}, {"assignee_role": "methodist"}]}
    if case == "direct_self":
        body = {"steps": [{"assignee_user_id": str(api.actor)}]}
    response = await api.client.post(f"{ROOT}/{doc['id']}/route", json=body)
    assert response.status_code == (422 if case in ("self", "direct_self") else 503), response.text
    state = await _state(api, doc)
    assert state[0] == "draft" and not state[1] and not state[2]
    assert len(state[3]) == len(state[4]) == 1


@pytest.mark.parametrize("operation", ["start", "approve", "reject"])
async def test_event_failure_rolls_back_route_decision_and_audit(api, monkeypatch, operation):
    """Откатить весь переход при сбое outbox и успешно повторить запрос после восстановления."""
    if operation == "start":
        doc = (await api.client.post(ROOT, json=DOC)).json()
        body = {"steps": [{"assignee_user_id": str(uuid4())}]}
        path = f"{ROOT}/{doc['id']}/route"
        kwargs = {"json": body}
    else:
        doc, users, _, route = await _start(api)
        _identity(monkeypatch, users[0])
        path = f"{ROOT}/tasks/{route['steps'][0]['task']['id']}/{operation}"
        kwargs = {}
    before = await _state(api, doc)

    async def unavailable(*args, **kwargs):
        raise ApiError(503, "outbox_unavailable", "Недоступен журнал событий")

    with monkeypatch.context() as context:
        context.setattr("app.services.teacher_docs.publish", unavailable)
        assert (await api.client.post(path, **kwargs)).status_code == 503
    after = await _state(api, doc)
    assert before[0] == after[0]
    assert [len(rows) for rows in before[1:]] == [len(rows) for rows in after[1:]]
    assert all(task.status == "pending" for task in after[2])
    assert (await api.client.post(path, **kwargs)).status_code == 200


async def test_pending_attachment_blocks_start_and_started_document_is_locked(api):
    """Не согласовывать незагруженные файлы и не менять содержимое после запуска."""
    doc = (await api.client.post(ROOT, json=DOC)).json()
    file_id = uuid4()
    async with api.sessions() as session, session.begin():
        session.add(
            DocAttachment(
                id=file_id,
                doc_id=UUID(doc["id"]),
                filename="a.pdf",
                media_type="application/pdf",
                size_bytes=1,
            )
        )
    body = {"steps": [{"assignee_user_id": str(uuid4())}]}
    assert (await api.client.post(f"{ROOT}/{doc['id']}/route", json=body)).status_code == 409
    async with api.sessions() as session, session.begin():
        attachment = await session.get(DocAttachment, file_id)
        attachment.ready = True
    assert (await api.client.post(f"{ROOT}/{doc['id']}/route", json=body)).status_code == 200
    assert (await api.client.patch(f"{ROOT}/{doc['id']}", json={"title": "Новое"})).status_code == 409
    assert (await api.client.delete(f"{ROOT}/{doc['id']}/attachments/{file_id}")).status_code == 409


@pytest.mark.parametrize(
    "body",
    [
        {"steps": []},
        {"steps": [{}]},
        {"steps": [{"assignee_role": ""}]},
        {"steps": [{"assignee_user_id": str(uuid4()), "assignee_role": "teacher"}]},
        {"steps": [{"assignee_user_id": str(uuid4()), "order": 2}]},
    ],
)
async def test_invalid_route_is_problem_400(api, body):
    """Отклонить пустые шаги, два адресата и клиентские номера порядка."""
    doc = (await api.client.post(ROOT, json=DOC)).json()
    response = await api.client.post(f"{ROOT}/{doc['id']}/route", json=body)
    assert response.status_code == 400 and response.headers["content-type"] == "application/problem+json"


async def test_unknown_task_and_document_are_404(api):
    """Вернуть контролируемый ответ для неизвестных идентификаторов."""
    assert (await api.client.post(f"{ROOT}/tasks/{uuid4()}/approve")).status_code == 404
    assert (await api.client.get(f"{ROOT}/{uuid4()}/route")).status_code == 404


async def test_foreign_task_does_not_wait_for_document_lock(api, monkeypatch):
    """Вернуть 422 чужому согласующему без ожидания блокировки документа."""
    doc, _, _, route = await _start(api)
    task = route["steps"][0]["task"]["id"]
    _identity(monkeypatch, api.other)
    async with api.sessions() as session, session.begin():
        await session.execute(select(DocItem).where(DocItem.id == UUID(doc["id"])).with_for_update())
        response = await asyncio.wait_for(api.client.post(f"{ROOT}/tasks/{task}/approve"), timeout=3)
        assert response.status_code == 422


async def test_inconsistent_future_task_is_rejected_without_partial_changes(api, monkeypatch):
    """Отказаться от перехода, если сохранённая история содержит лишнюю будущую задачу."""
    doc, users, _, route = await _start(api)
    first, future = route["steps"][:2]
    async with api.sessions() as session, session.begin():
        session.add(
            DocApprovalTask(
                doc_id=UUID(doc["id"]),
                step_id=UUID(future["id"]),
                assignee_user_id=users[1],
                status="pending",
            )
        )
    _identity(monkeypatch, users[0])
    response = await api.client.post(f"{ROOT}/tasks/{first['task']['id']}/approve")
    assert response.status_code == 409 and response.json()["code"] == "doc_task_not_current"
    state = await _state(api, doc)
    assert state[0] == "in_review" and len(state[2]) == 2
    assert all(task.status == "pending" for task in state[2])
    assert len(state[3]) == len(state[4]) == 2
