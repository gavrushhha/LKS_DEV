"""Проверка готового JSON без capability query в штатных HTTP логах."""

import asyncio
import json
import logging
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime
from io import StringIO
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
import structlog
from aiokafka import AIOKafkaProducer
from aiokafka.conn import AIOKafkaConnection, SaslPlainAuthenticator
from aiokafka.protocol.admin import SaslAuthenticateRequest
from aiormq.abc import ChannelFrame
from aiormq.connection import Connection
from pamqp.body import ContentBody
from pamqp.commands import Basic

from app.core.logging import configure_logging, get_logger
from app.models.outbox import OutboxEvent
from scripts.relay_outbox_kafka import send_to_kafka
from scripts.relay_outbox_rabbitmq import send_to_rabbit


@pytest.fixture
def configured_logging():
    """Восстановить глобальные обработчики после проверки настоящей конфигурации."""
    root = logging.getLogger()
    previous_handlers, previous_level = root.handlers[:], root.level
    names = ("uvicorn", "uvicorn.error", "uvicorn.access", "httpx", "aiokafka", "aiormq", "aio_pika")
    previous = {
        name: (
            logging.getLogger(name).handlers[:],
            logging.getLogger(name).filters[:],
            logging.getLogger(name).propagate,
            logging.getLogger(name).level,
        )
        for name in names
    }
    config = structlog.get_config().copy()
    logging.getLogger("httpx").setLevel(logging.INFO)
    yield
    for handler in root.handlers:
        handler.close()
    root.handlers, root.level = previous_handlers, previous_level
    for name, (handlers, filters, propagate, level) in previous.items():
        logger = logging.getLogger(name)
        logger.handlers, logger.filters, logger.propagate, logger.level = handlers, filters, propagate, level
    structlog.configure(**config)


@pytest.mark.parametrize(
    "query",
    ["token={marker}", "other=1&token={marker}&token={marker}", "%74oken={marker}&%2574oken={marker}"],
)
def test_uvicorn_access_record_removes_entire_query_before_json(configured_logging, query):
    marker = "synthetic_capability_marker"
    path = f"/api/v1/statements/files/{uuid4()}"
    logger = logging.getLogger("uvicorn.access")
    record = logger.makeRecord(
        logger.name,
        logging.INFO,
        "synthetic.py",
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:1234", "GET", path + "?" + query.format(marker=marker), "1.1", 200),
        None,
    )
    stream = StringIO()
    with redirect_stdout(stream):
        configure_logging()
        logger.handle(record)
    output = stream.getvalue()
    payload = json.loads(output)
    assert marker not in output and "?" not in output and "token" not in output
    assert record.args[2] == path
    assert payload == {
        "event": f'127.0.0.1:1234 - "GET {path} HTTP/1.1" 200',
        "level": "info",
        "logger": "uvicorn.access",
    }


def test_httpx_and_structlog_file_urls_do_not_leak_query(configured_logging):
    marker = "synthetic_nested_capability_marker"
    path = f"/api/v1/statements/files/{uuid4()}"
    url = "http://test" + path + "?%74oken=" + marker + "&token=" + marker
    stream = StringIO()
    with redirect_stdout(stream):
        configure_logging()
        logging.getLogger("httpx").info(
            'HTTP Request: %s %s "%s %d %s"', "GET", httpx.URL(url), "HTTP/1.1", 200, "OK"
        )
        get_logger("app.files").info(
            "file_issued",
            download_url=url,
            nested={"url": url, "urls": (url,)},
            message="GET " + url + " HTTP/1.1",
            status=200,
        )
    output = stream.getvalue()
    assert marker not in output and "?" not in output and "%74oken" not in output
    records = [json.loads(line) for line in output.splitlines()]
    assert records[0]["event"] == f'HTTP Request: GET http://test{path} "HTTP/1.1 200 OK"'
    assert records[1]["event"] == "file_issued" and records[1]["status"] == 200
    assert records[1]["download_url"] == "http://test" + path
    assert records[1]["nested"]["url"] == "http://test" + path
    assert records[1]["nested"]["urls"] == ["http://test" + path]
    assert records[1]["message"] == "GET http://test" + path + " HTTP/1.1"


@pytest.mark.parametrize("fails", [False, True])
async def test_broker_debug_hides_auth_and_event_frames(configured_logging, fails):
    """Пропустить синтетические данные через кодеки библиотек без подключения к сети."""
    password, student = uuid4().hex, uuid4().hex
    event = OutboxEvent(
        id=uuid4(),
        event_type="grade.created",
        subject=str(uuid4()),
        occurred_at=datetime.now(UTC),
        data={"student_id": student, "value": "5"},
    )
    output = StringIO()
    with redirect_stdout(output):
        configure_logging("DEBUG")
        conn = AIOKafkaConnection("unused", 9092)
        conn._writer = MagicMock()
        conn._versions = {36: (0, 1)}
        auth = SaslPlainAuthenticator(
            loop=asyncio.get_running_loop(), sasl_plain_username="relay", sasl_plain_password=password
        )
        payload, _ = next(auth.authenticator_plain())
        conn.send(SaslAuthenticateRequest(payload), expect_response=False)
        conn._writer = None
        producer = AIOKafkaProducer(bootstrap_servers="unused", enable_idempotence=True, acks="all")
        producer.client._wait_on_metadata = AsyncMock()
        producer._partition = MagicMock(return_value=0)
        done = asyncio.get_running_loop().create_future()
        if fails:
            done.set_exception(ConnectionError(student))
        else:
            done.set_result(None)
        producer._message_accumulator.add_message = AsyncMock(return_value=done)
        try:
            if fails:
                with pytest.raises(ConnectionError):
                    await send_to_kafka(producer, "test", event)
            else:
                await send_to_kafka(producer, "test", event)
        finally:
            await producer.stop()
        exchange = MagicMock()
        exchange.publish = AsyncMock(return_value=Basic.Nack() if fails else Basic.Ack())
        if fails:
            with pytest.raises(RuntimeError):
                await send_to_rabbit(exchange, event)
        else:
            await send_to_rabbit(exchange, event)
        body = exchange.publish.await_args.args[0].body
        frame = ChannelFrame.marshall(1, [ContentBody(body)])
        writer, connection = MagicMock(), MagicMock()
        writer.drain = AsyncMock()
        connection.write_queue = asyncio.Queue()
        connection.write_queue.put_nowait(frame)
        connection.write_queue.put_nowait(replace(frame, payload=b"", should_close=True))
        await asyncio.wait_for(Connection._Connection__writer(connection, writer), timeout=1)
        for library in ("aiokafka", "aiormq", "aio_pika"):
            logging.getLogger(f"{library}.transport").warning("frame %s", body)
        get_logger("app.events.relay").warning("outbox_delivery_deferred", error_type="ConnectionError")
    log = output.getvalue()
    assert "outbox_delivery_deferred" in log and "ConnectionError" in log
    assert password not in log and student not in log
