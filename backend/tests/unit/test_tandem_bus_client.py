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
        wire_fields = {"absent": "1"} if fields else {}
        assert packet["body"]["entityList"] == [{ENTITY: {"id": str(record_id), **wire_fields}}]
        reply = {"header": {"messageId": str(reply_id)}}
        if operation != "delete":
            reply["body"] = {"entityList": [{ENTITY: {"id": str(record_id), "absent": "1"}}]}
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


async def test_observed_portfolio_kind_roundtrip_preserves_field_types():
    entity = "lksStudentPortfolioElementKind"
    target = uuid4()
    original = {"isUsed": False, "priority": 1000, "name": "Пример", "iD": "0007"}
    encoded = {"isUsed": "0", "priority": "1000", "name": "Пример", "iD": "0007"}

    def handler(request):
        packet = json.loads(request.content)["request"]["body"]["entityList"]
        if request.url.path.endswith("/insert"):
            assert packet == [{entity: {"id": str(target), **encoded}}]
        else:
            assert packet == [{entity: {"id": str(target)}}]
        return httpx.Response(
            200,
            json={
                "response": {
                    "header": {"messageId": str(uuid4())},
                    "body": {
                        "entityList": [
                            {
                                entity: {
                                    "id": str(target),
                                    **encoded,
                                }
                            }
                        ]
                    },
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = _client(http)
        await client.send(uuid4(), "insert", entity, target, original)
        assert await client.retrieve(entity, target) == original


@pytest.mark.parametrize("value", [None, -3, 0, 2**63 - 1])
async def test_nullable_long_uses_the_scalar_wire_format(value):
    target = uuid4()

    def handler(request):
        record = json.loads(request.content)["request"]["body"]["entityList"][0]
        wire = "" if value is None else str(value)
        if request.url.path.endswith("/update"):
            assert record[ENTITY]["gradeAsLong"] == wire
        return httpx.Response(
            200,
            json={
                "response": {
                    "header": {"messageId": str(uuid4())},
                    "body": {"entityList": [{ENTITY: {"id": str(target), "gradeAsLong": wire}}]},
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = _client(http)
        await client.send(uuid4(), "update", ENTITY, target, {"gradeAsLong": value})
        assert await client.retrieve(ENTITY, target) == {"gradeAsLong": value}


@pytest.mark.parametrize("field", [{"absent": "maybe"}, {"gradeAsLong": str(2**63)}])
async def test_invalid_remote_scalar_stops_the_full_record_update(field):
    target = uuid4()
    reply = {
        "response": {
            "header": {"messageId": str(uuid4())},
            "body": {
                "entityList": [{ENTITY: {"id": str(target), **field}}],
            },
        }
    }
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=reply))
    async with httpx.AsyncClient(transport=transport) as http:
        with pytest.raises(BusError):
            await _client(http).retrieve(ENTITY, target)
