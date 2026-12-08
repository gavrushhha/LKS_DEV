"""Контракт запросов и подтверждений REST-адаптера Тандема."""

import json
from uuid import uuid4

import httpx
import pytest

from app.integrations.tandem.client import BusError, TandemBusClient

ENTITY = "trJournalGroupEventStudentResult"


def _client(http):
    return TandemBusClient(
        http,
        base_url="https://test.invalid/nsirest/",
        username="dev_api",
        password=uuid4().hex,
        source="dev_api",
        destination="nsi",
    )


@pytest.mark.parametrize("operation", ["insert", "update", "delete", "retrieve"])
async def test_json_protocol_and_acknowledgment(operation):
    record_id, message_id, reply_id = uuid4(), uuid4(), uuid4()
    fields = {"absent": True} if operation in {"insert", "update"} else {}

    def handler(request):
        assert request.method == "POST"
        assert request.url.path == "/nsirest/" + operation
        assert request.headers["Content-Type"] == "application/json;charset=UTF-8"
        assert request.headers["Authorization"].startswith("Basic ")
        packet = json.loads(request.content)["request"]
        assert packet["header"] == {
            "srcSubsystemCode": "dev_api",
            "dstSubsystemCode": "nsi",
            "representation": "COMPLETE",
            "messageId": str(message_id) if operation != "retrieve" else packet["header"]["messageId"],
        }
        assert packet["body"]["entityList"] == [{ENTITY: {"id": str(record_id), **fields}}]
        reply = {"header": {"messageId": str(reply_id)}}
        if operation != "delete":
            reply["body"] = {"entityList": [{ENTITY: {"id": str(record_id), "absent": True}}]}
        return httpx.Response(200, json={"response": reply})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = _client(http)
        if operation == "retrieve":
            assert await client.retrieve(ENTITY, record_id) == {"absent": True}
        else:
            await client.send(message_id, operation, ENTITY, record_id, fields)


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (302, {}),
        (401, {}),
        (503, {}),
        (200, {}),
        (200, {"response": {"header": {"messageId": str(uuid4())}, "error": {"details": "private"}}}),
        (200, {"response": {"header": {"messageId": "invalid"}}}),
        (200, {"response": {"header": {"messageId": str(uuid4())}, "body": {"entityList": []}}}),
        (
            200,
            {
                "response": {
                    "header": {"messageId": str(uuid4())},
                    "body": {"entityList": [{ENTITY: {"id": str(uuid4())}}]},
                }
            },
        ),
    ],
)
async def test_unconfirmed_mutations_remain_failures(status, body):
    transport = httpx.MockTransport(lambda req: httpx.Response(status, json=body))
    async with httpx.AsyncClient(transport=transport) as http:
        with pytest.raises(BusError) as error:
            await _client(http).send(uuid4(), "update", ENTITY, uuid4(), {})
    assert "private" not in str(error.value)


@pytest.mark.parametrize("empty", [{}, {"body": {"entityList": []}}])
async def test_known_empty_retrieve_is_not_a_transport_failure(empty):
    reply = {"response": {"header": {"messageId": str(uuid4())}, **empty}}
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=reply))
    async with httpx.AsyncClient(transport=transport) as http:
        assert await _client(http).retrieve(ENTITY, uuid4()) is None


@pytest.mark.parametrize("operation", ["insert", "update"])
async def test_only_header_does_not_acknowledge_a_written_record(operation):
    reply = {"response": {"header": {"messageId": str(uuid4())}}}
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=reply))
    async with httpx.AsyncClient(transport=transport) as http:
        with pytest.raises(BusError):
            await _client(http).send(uuid4(), operation, ENTITY, uuid4(), {})


@pytest.mark.parametrize("body", [None, {}, {"entityList": None}])
async def test_malformed_body_does_not_authorize_creating_a_missing_record(body):
    reply = {"response": {"header": {"messageId": str(uuid4())}, "body": body}}
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=reply))
    async with httpx.AsyncClient(transport=transport) as http:
        with pytest.raises(BusError):
            await _client(http).retrieve(ENTITY, uuid4())


async def test_transport_failure_is_retryable_and_sanitized():
    def handler(request):
        raise httpx.ReadTimeout("private text")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(BusError, match="ReadTimeout") as error:
            await _client(http).send(uuid4(), "delete", ENTITY, uuid4(), {})
    assert "private" not in str(error.value)
