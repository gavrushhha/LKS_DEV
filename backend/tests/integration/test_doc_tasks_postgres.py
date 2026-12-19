"""Проверки входящих задач, пагинации и прав через HTTP и настоящую PostgreSQL."""

from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from test_teacher_docs_api_postgres import ROOT
from test_teacher_docs_api_postgres import api as api
from test_teacher_docs_api_postgres import docs_dsn as docs_dsn

from app.core.access_deps import get_access_client
from app.core.deps import User, get_current_user
from app.core.errors import ApiError
from app.integrations.access import AccessClient
from app.main import app
from app.models.journal import AuditRecord
from app.models.outbox import OutboxEvent
from app.models.teacher_docs import DocApprovalTask, DocItem, DocRouteStep

pytestmark = pytest.mark.integration
TASKS = ROOT + "/tasks"


async def _seed(api, count=1, changes=None):
    """Сохранить задачи с предсказуемым порядком UUID и независимыми документами."""
    tasks = []
    async with api.sessions() as session, session.begin():
        for index in range(1, count + 1):
            data = (changes or {}).get(index, {})
            assignee = data.get("assignee", api.actor)
            role = data.get("role")
            status = data.get("status", "pending")
            doc = DocItem(
                id=uuid4(),
                owner_teacher_id=api.other,
                type="outgoing",
                title="Закрытая карточка",
                status="in_review" if status == "pending" else status,
            )
            step = DocRouteStep(
                id=uuid4(),
                doc_id=doc.id,
                order=1,
                assignee_user_id=None if role else assignee,
                assignee_role=role,
                resolved_user_id=assignee,
            )
            task = DocApprovalTask(
                id=UUID(int=index), doc_id=doc.id, step_id=step.id, assignee_user_id=assignee, status=status
            )
            session.add(doc)
            await session.flush()
            session.add(step)
            await session.flush()
            session.add(task)
            tasks.append(task)
    return tasks


async def test_empty_inbox_is_static_route_and_does_not_query_access(api):
    """Распознать tasks как список, а не UUID карточки, и вернуть пустую страницу."""
    response = await api.client.get(TASKS)
    assert response.status_code == 200 and response.json() == {"items": [], "next_cursor": None}
    assert response.headers["cache-control"] == "private, no-store"
    api.provider.has_access.assert_not_awaited()


async def test_only_assigned_tasks_and_minimal_fields_without_card_access(api):
    """Не выдать чужие задачи, поля карточки или возможность подменить согласующего."""
    tasks = await _seed(api, 4, {2: {"assignee": api.other}, 4: {"status": "approved"}})
    response = await api.client.get(TASKS, params={"assignee_user_id": str(api.other)})
    assert response.status_code == 200, response.text
    body = response.json()
    assert [row["id"] for row in body["items"]] == [str(tasks[index].id) for index in (0, 2)]
    assert body["next_cursor"] is None
    assert all(set(row) == {"id", "doc_id", "step_id", "assignee_user_id", "status"} for row in body["items"])
    assert (await api.client.get(f"{ROOT}/{tasks[0].doc_id}")).status_code == 403
    assert (await api.client.get(f"{ROOT}/{tasks[0].doc_id}/route")).status_code == 403
    for call in api.provider.has_access.await_args_list[:2]:
        assert call.args[1] == "teacher_doc" and call.args[3] == "doc_task_read"
    async with api.sessions() as session:
        ids = [task.doc_id for task in tasks]
        assert (
            await session.scalar(
                select(func.count()).select_from(AuditRecord).where(AuditRecord.entity_id.in_(ids))
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(OutboxEvent)
                .where(OutboxEvent.subject.in_([str(uid) for uid in ids]))
            )
            == 0
        )


async def test_pagination_filters_access_before_filling_pages(api):
    """Пропустить недоступные строки до и между видимыми задачами без пустых страниц."""
    tasks = await _seed(api, 8, {2: {"assignee": api.other}})
    visible = {tasks[index].doc_id for index in (2, 4, 6)}
    api.provider.has_access.side_effect = lambda user, resource, doc, action: UUID(doc) in visible
    first = await api.client.get(TASKS, params={"limit": 2})
    assert first.status_code == 200, first.text
    body = first.json()
    assert [row["id"] for row in body["items"]] == [str(tasks[index].id) for index in (2, 4)]
    assert body["next_cursor"] == str(tasks[4].id)
    second = (await api.client.get(TASKS, params={"limit": 2, "cursor": body["next_cursor"]})).json()
    assert [row["id"] for row in second["items"]] == [str(tasks[6].id)]
    assert second["next_cursor"] is None


async def test_page_crosses_internal_scan_boundary_without_losing_visible_task(api):
    """Найти разрешённые задачи за первой порцией скрытых строк и корректно завершить список."""
    tasks = await _seed(api, 103)
    visible = {tasks[100].doc_id, tasks[102].doc_id}
    api.provider.has_access.side_effect = lambda user, resource, doc, action: UUID(doc) in visible
    first = (await api.client.get(TASKS, params={"limit": 1})).json()
    assert [row["id"] for row in first["items"]] == [str(tasks[100].id)]
    assert first["next_cursor"] == str(tasks[100].id)
    second = (await api.client.get(TASKS, params={"limit": 1, "cursor": first["next_cursor"]})).json()
    assert [row["id"] for row in second["items"]] == [str(tasks[102].id)]
    assert second["next_cursor"] is None


async def test_full_page_without_visible_lookahead_has_no_cursor(api):
    """Не выдавать курсор следующей страницы, когда за полной страницей скрыты все задачи."""
    tasks = await _seed(api, 4)
    allowed = {str(tasks[0].doc_id), str(tasks[1].doc_id)}
    api.provider.has_access.side_effect = lambda user, resource, doc, action: doc in allowed
    result = (await api.client.get(TASKS, params={"limit": 2})).json()
    assert len(result["items"]) == 2 and result["next_cursor"] is None


@pytest.mark.parametrize("status", ["pending", "approved", "rejected"])
async def test_status_filter_uses_task_state(api, status):
    """Разделить текущие задачи и сохранённые одобрения и отказы."""
    tasks = await _seed(api, 3, {2: {"status": "approved"}, 3: {"status": "rejected"}})
    response = await api.client.get(TASKS, params={"status": status})
    assert response.status_code == 200
    assert [row["id"] for row in response.json()["items"]] == [
        str(task.id) for task in tasks if task.status == status
    ]


async def test_role_loss_hides_task_and_admin_has_no_bypass(api, monkeypatch):
    """Проверить текущую роль назначенного сотрудника и отсутствие обхода по admin."""
    tasks = await _seed(api, 3, {1: {"role": "methodist"}, 2: {"role": "methodist", "assignee": api.other}})
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User(str(api.actor), "admin", ("admin",))
    )
    assert [row["id"] for row in (await api.client.get(TASKS)).json()["items"]] == [str(tasks[2].id)]
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user, lambda: User(str(api.actor), "methodist", ("methodist",))
    )
    assert [row["id"] for row in (await api.client.get(TASKS)).json()["items"]] == [
        str(tasks[index].id) for index in (0, 2)
    ]


async def test_fresh_task_read_grant_is_separate_and_revocation_ignores_cache(api, monkeypatch):
    """Не подменять право чтения правом решения и не принимать устаревшее разрешение Redis."""
    task = (await _seed(api))[0]
    redis = AsyncMock(get=AsyncMock(return_value=b"true"))
    access = AccessClient(api.provider, redis)
    monkeypatch.setitem(app.dependency_overrides, get_access_client, lambda: access)
    assert len((await api.client.get(TASKS)).json()["items"]) == 1
    api.provider.has_access.side_effect = lambda user, resource, doc, action: (
        action in {"doc_approve", "doc_reject"}
    )
    result = await api.client.get(TASKS)
    assert result.status_code == 200 and result.json() == {"items": [], "next_cursor": None}
    redis.get.assert_not_awaited()
    api.provider.has_access.assert_awaited_with(
        str(api.actor), "teacher_doc", str(task.doc_id), "doc_task_read"
    )


async def test_access_failure_returns_503_without_partial_page(api):
    """Не отдавать частично заполненную страницу при недоступности решения о доступе."""
    await _seed(api, 2)
    api.provider.has_access.side_effect = [
        True,
        ApiError(503, "access_unavailable", "Проверка прав недоступна"),
    ]
    response = await api.client.get(TASKS)
    assert response.status_code == 503 and response.json()["code"] == "access_unavailable"
    assert "items" not in response.json() and response.headers["content-type"] == "application/problem+json"


@pytest.mark.parametrize(
    "params",
    [{"limit": 0}, {"limit": 101}, {"limit": "abc"}, {"cursor": "bad"}, {"status": "draft"}, {"status": ""}],
)
async def test_invalid_query_is_problem_400(api, params):
    """Отклонить неверный статус, курсор и размер страницы единым форматом ошибки."""
    response = await api.client.get(TASKS, params=params)
    assert response.status_code == 400 and response.headers["content-type"] == "application/problem+json"


async def test_foreign_cursor_does_not_grant_foreign_tasks(api):
    """Использовать UUID только как границу сортировки, сохраняя область пользователя."""
    tasks = await _seed(api, 3, {2: {"assignee": api.other}})
    result = await api.client.get(TASKS, params={"cursor": str(tasks[1].id)})
    assert result.status_code == 200
    assert [row["id"] for row in result.json()["items"]] == [str(tasks[2].id)]
