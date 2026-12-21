"""Проверки отмены и очистки загрузки результата заявки."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from starlette.requests import Request

from app.api.v1.student_requests import upload_result
from app.core.deps import User


async def test_cancelled_upload_waits_for_store_then_removes_file(synthetic_pdf) -> None:
    """Не удалять объект до завершения прерванной записи в хранилище."""
    started, finish = asyncio.Event(), asyncio.Event()

    async def put(key: str, content: bytes, media_type: str) -> None:
        started.set()
        await finish.wait()

    storage = SimpleNamespace(put=put, delete=AsyncMock())
    session = SimpleNamespace(add=MagicMock(), commit=AsyncMock())
    item = SimpleNamespace(id=uuid4(), scope_id="group", status="in_progress")
    service = SimpleNamespace(
        get=AsyncMock(return_value=item), authorize=AsyncMock(), repo=SimpleNamespace(session=session)
    )

    async def receive():
        return {"type": "http.request", "body": synthetic_pdf, "more_body": False}

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/",
            "headers": [(b"content-type", b"application/pdf")],
            "app": SimpleNamespace(state=SimpleNamespace(statement_files=storage)),
        },
        receive,
    )
    task = asyncio.create_task(
        upload_result(item.id, request, User(str(uuid4()), "staff", ("methodist",)), service)
    )
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    await asyncio.sleep(0)
    storage.delete.assert_not_awaited()
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    storage.delete.assert_awaited_once()
    session.add.assert_not_called()
