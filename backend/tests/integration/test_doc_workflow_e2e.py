"""Сквозное согласование через настоящий HTTP, PostgreSQL и серверную dev-политику."""

import asyncio
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import uvicorn
from test_teacher_docs_api_postgres import DOC, ROOT
from test_teacher_docs_api_postgres import api as api
from test_teacher_docs_api_postgres import docs_dsn as docs_dsn

from app.core.access_deps import get_access_client
from app.core.config import settings
from app.core.deps import get_current_user
from app.integrations.access import AccessClient
from app.integrations.access_stub import StubAccessProvider, StubGrant, StubPolicy, StubPrincipal
from app.main import app

pytestmark = [pytest.mark.integration, pytest.mark.e2e]


@pytest.fixture
async def acceptance(api, monkeypatch, unused_tcp_port):
    """Открыть HTTP-порт и заменить только внешний identity/access серверной политикой."""
    monkeypatch.setattr(settings, "sed_provider", "stub")
    actors = [api.actor, uuid4(), uuid4(), uuid4()]
    tokens = [f"workflow-{index}" for index in range(len(actors))]
    principals = tuple(
        StubPrincipal(id=actor, login=f"user-{index}", roles=("teacher" if index == 0 else "methodist",))
        for index, actor in enumerate(actors)
    )
    grants = [
        StubGrant(
            user_id=api.actor,
            resource="teacher",
            resource_id=str(api.actor),
            actions=(
                "doc_create",
                "doc_read",
                "doc_write",
                "doc_submit",
                "doc_sed_register",
                "doc_archive",
                "doc_download",
            ),
        )
    ]

    def configure(doc_id=None, *, omit_owner_actions=()):
        permissions = [
            grant.model_copy(
                update={
                    "actions": tuple(action for action in grant.actions if action not in omit_owner_actions)
                }
            )
            for grant in grants
        ] + (
            [
                StubGrant(
                    user_id=actor,
                    resource="teacher_doc",
                    resource_id=doc_id,
                    actions=("doc_approve", "doc_reject", "doc_task_read"),
                )
                for actor in actors[1:]
            ]
            if doc_id
            else []
        )
        provider = StubAccessProvider(
            StubPolicy(
                principals=principals,
                token_hashes={
                    sha256(token.encode()).hexdigest(): actor
                    for token, actor in zip(tokens, actors, strict=True)
                },
                grants=tuple(permissions),
            )
        )
        app.state.access_stub, app.state.access_client = provider, AccessClient(provider)

    configure()
    for dependency in (get_current_user, get_access_client):
        monkeypatch.delitem(app.dependency_overrides, dependency)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=unused_tcp_port,
            lifespan="off",
            log_config=None,
            access_log=False,
            ws="none",
        )
    )
    running = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(10):
            while not server.started:
                if running.done():
                    await running
                    pytest.fail("HTTP-сервер остановился до запуска")
                await asyncio.sleep(0.01)
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{unused_tcp_port}", trust_env=False, timeout=10
        ) as client:
            yield SimpleNamespace(
                client=client, actors=actors, tokens=tokens, configure=configure, sessions=api.sessions
            )
    finally:
        server.should_exit = True
        await asyncio.wait_for(running, timeout=10)


@pytest.mark.parametrize("count,reject", [(2, False), (3, False), (3, True)])
async def test_real_http_linear_route(acceptance, monkeypatch, count, reject):
    """Пройти согласование двумя или тремя сотрудниками и остановить маршрут при отказе."""
    client, actors, tokens = acceptance.client, acceptance.actors, acceptance.tokens

    def headers(index):
        return {"Authorization": f"Bearer {tokens[index]}"}

    assert (await client.post(ROOT, json=DOC)).status_code == 401
    assert (await client.get(f"{ROOT}/tasks")).status_code == 401
    response = await client.post(ROOT, json=DOC, headers=headers(0))
    assert response.status_code == 201, response.text
    doc = response.json()
    acceptance.configure(doc["id"])
    body = {"steps": [{"assignee_user_id": str(actor)} for actor in actors[1 : count + 1]]}
    response = await client.post(f"{ROOT}/{doc['id']}/route", json=body, headers=headers(0))
    assert response.status_code == 200, response.text
    task = response.json()["steps"][0]["task"]["id"]
    assert (await client.post(f"{ROOT}/tasks/{task}/approve", headers=headers(0))).status_code == 422
    assert (await client.get(f"{ROOT}/tasks", headers=headers(0))).json()["items"] == []
    for future in range(2, count + 1):
        assert (await client.get(f"{ROOT}/tasks", headers=headers(future))).json()["items"] == []
    for step in range(1, count + 1):
        inbox = await client.get(
            f"{ROOT}/tasks", params={"status": "pending", "limit": 1}, headers=headers(step)
        )
        assert inbox.status_code == 200, inbox.text
        assert [item["id"] for item in inbox.json()["items"]] == [task]
        assert inbox.json()["next_cursor"] is None
        action = "reject" if reject and step == 2 else "approve"
        decided = task
        response = await client.post(f"{ROOT}/tasks/{task}/{action}", headers=headers(step))
        assert response.status_code == 200, response.text
        task = response.json()["next_task_id"]
        assert (await client.get(f"{ROOT}/tasks", headers=headers(step))).json()["items"] == []
        history = await client.get(
            f"{ROOT}/tasks",
            params={"status": "rejected" if action == "reject" else "approved"},
            headers=headers(step),
        )
        assert [item["id"] for item in history.json()["items"]] == [decided]
        if action == "reject":
            break
    assert task is None
    result = await client.get(f"{ROOT}/{doc['id']}/route", headers=headers(0))
    assert result.status_code == 200 and result.json()["status"] == ("rejected" if reject else "approved")
    tasks = [step["task"] for step in result.json()["steps"]]
    assert sum(task is not None for task in tasks) == (2 if reject else count)
    sed_path = f"{ROOT}/{doc['id']}/sed"
    registration = await client.post(sed_path + "/register", headers=headers(0))
    if reject:
        assert registration.status_code == 409
    else:
        assert registration.status_code == 200 and registration.json()["provider"] == "stub"
        assert registration.json()["status"] == "registered"
        read = await client.get(sed_path, headers=headers(0))
        repeated = await client.post(sed_path + "/register", headers=headers(0))
        assert read.json() == repeated.json() == registration.json()
        assert (await client.get(sed_path, headers=headers(1))).status_code == 403
        monkeypatch.setattr(settings, "sed_provider", "real")
        assert (await client.post(sed_path + "/register", headers=headers(0))).status_code == 501
        assert (await client.get(sed_path, headers=headers(0))).status_code == 501
    assert (
        await client.patch(f"{ROOT}/{doc['id']}", json={"title": "Поздняя правка"}, headers=headers(0))
    ).status_code == 409
