"""Остановка отдельного процесса Kafka при незавершённой отправке и последующий повтор."""

import asyncio
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from aiokafka import AIOKafkaProducer
from aiokafka.errors import RequestTimedOutError
from sqlalchemy import delete, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.outbox import OutboxEvent
from app.models.statement_support import StatementEvent
from scripts import relay_outbox_kafka as relay

pytestmark = pytest.mark.integration
BACKEND = Path(__file__).resolve().parents[2]


def _worker():
    # Реальные очередь, sender и закрытие aiokafka. Брокер подменяется после получения PID.
    producers = []
    attempts = []
    active = []
    retry = os.environ["PROBE_MODE"] == "timeout"

    async def transport(node, request):
        packet = bytes(request._topics[0][1][0][1])
        attempts.append(os.environ["PROBE_EVENT_ID"].encode() in packet)
        active.append(sum(not p._sender.sender_task.done() for p in producers))
        await asyncio.sleep(0.01)
        if retry:
            raise RequestTimedOutError()
        return SimpleNamespace(API_VERSION=0, topics=[("test", [(0, 0, 0)])])

    def factory(**kwargs):
        if producers:
            raise SystemExit(3)  # Запрещена замена зависшего отправителя до выхода процесса.
        producer = AIOKafkaProducer(**kwargs, retry_backoff_ms=20)
        producer.client.bootstrap = AsyncMock()
        producer._txn_manager.set_pid_and_epoch(1, 0)
        producer.client._wait_on_metadata = AsyncMock()
        producer._partition = MagicMock(return_value=0)
        producer.client.cluster.leader_for_partition = MagicMock(return_value=1)
        producer.client.send = AsyncMock(side_effect=transport)
        producer.client._maybe_wait_metadata = AsyncMock()
        producers.append(producer)
        return producer

    target = "deliver_statement_event" if "--statements" in sys.argv else "relay_one"
    deliver = getattr(relay, target)

    async def once_delivered(*args, **kwargs):
        result = await deliver(*args, **kwargs)
        if result is True or result == "delivered":
            raise KeyboardInterrupt
        return result

    setattr(relay, target, once_delivered)
    relay.AIOKafkaProducer = factory
    relay._KAFKA_TIMEOUT_SECONDS = 0.4
    try:
        return relay.main()
    finally:
        print(
            json.dumps(
                {
                    "producers": len(producers),
                    "calls": len(attempts),
                    "same_id": all(attempts),
                    "peak": max(active, default=0),
                    "stopped": all(p._sender.sender_task.done() for p in producers),
                }
            )
        )


@pytest.mark.parametrize("statements", [False, True], ids=["outbox", "statements"])
async def test_kafka_process_exit_and_recovery(statements):
    """Проверить выход процесса и доставку с прежним ID после перезапуска."""
    dsn = os.environ.get("LKS_OUTBOX_TEST_DSN", "")
    if not dsn:
        pytest.skip("Нужна отдельная тестовая PostgreSQL")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_test"):
        pytest.fail("Разрешена только отдельная PostgreSQL БД с именем *_test")
    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine)
    event_id, subject = uuid4(), uuid4()
    now = datetime.now(UTC)
    model = StatementEvent if statements else OutboxEvent
    confirmation = StatementEvent.delivered_at if statements else OutboxEvent.published_at
    try:
        async with sessions.begin() as session:
            if await session.scalar(select(model.id).where(confirmation.is_(None)).limit(1)):
                pytest.skip("Тест требует отдельную БД без ожидающих событий")
            if statements:
                envelope = {
                    "specversion": "1.0",
                    "id": str(event_id),
                    "source": "/lks/statements",
                    "type": "statement.formed",
                    "time": now.isoformat(),
                    "subject": str(subject),
                    "data": {"statement_id": str(subject)},
                }
                session.add(
                    StatementEvent(
                        id=event_id,
                        statement_id=subject,
                        event_type="statement.formed",
                        envelope=envelope,
                        created_at=now,
                    )
                )
            else:
                session.add(
                    OutboxEvent(
                        id=event_id,
                        event_type="grade.created",
                        subject=str(subject),
                        data={"grade_id": str(subject)},
                        occurred_at=now,
                    )
                )

        command = [sys.executable, __file__, "--bootstrap", "unused", "--topic", "test", "--interval", "0.05"]
        if statements:
            command.append("--statements")
        for mode in ("timeout", "recovery"):
            env = os.environ | {
                "PYTHONPATH": os.pathsep.join([str(BACKEND), os.environ.get("PYTHONPATH", "")]),
                "APP_ENV": "dev",
                "LKS_DB_DSN": dsn,
                "KAFKA_USERNAME": "relay",
                "KAFKA_PASSWORD": uuid4().hex,
                "PROBE_MODE": mode,
                "PROBE_EVENT_ID": str(event_id),
            }
            process = await asyncio.to_thread(
                subprocess.run, command, cwd=BACKEND, env=env, capture_output=True, timeout=15
            )
            assert process.returncode == (1 if mode == "timeout" else 0)
            stats = json.loads(process.stdout.splitlines()[-1])
            assert stats["producers"] == stats["peak"] == 1 and stats["stopped"]
            assert stats["same_id"]
            print(json.dumps({"mode": mode, "statements": statements, "exit": process.returncode, **stats}))
            if mode == "timeout":
                logs = [json.loads(line) for line in process.stdout.splitlines() if line.startswith(b"{")]
                assert any(
                    message.get("event") == "outbox_kafka_close_failed"
                    and message.get("error_type") == "TimeoutError"
                    for message in logs
                )
                assert stats["calls"] >= 2
            else:
                assert stats["calls"] == 1
            async with sessions() as session:
                row = await session.get(model, event_id)
                assert row is not None
                assert (getattr(row, confirmation.key) is None) == (mode == "timeout")
                if not statements:
                    assert (row.next_attempt_at is not None) == (mode == "timeout")
    finally:
        async with sessions.begin() as session:
            await session.execute(delete(model).where(model.id == event_id))
        await engine.dispose()


if __name__ == "__main__":
    raise SystemExit(_worker())
