"""Контрактные проверки безопасной диагностики, хранения и AMQP без внешней отправки."""

import json
from io import BytesIO
from unittest.mock import AsyncMock
from uuid import uuid4

import boto3
import pytest
from botocore.response import StreamingBody
from botocore.stub import Stubber
from pamqp.commands import Basic
from sqlalchemy.exc import DBAPIError

from app.core.errors import ApiError
from app.core.lks_db import create_lks_engine
from app.integrations.statement_files import LocalStatementFiles, S3StatementFiles
from app.integrations.statement_publisher import AmqpStatementPublisher


async def test_database_diagnostics_do_not_log_parameters_or_driver_detail(client, caplog, capfd):
    from app.main import app

    marker = "synthetic_private_row_value"
    params = {"rows": [{"student_name": marker, "total": "88"}]}

    async def fail():
        raise DBAPIError(
            "INSERT INTO synthetic VALUES ($1)", params, Exception(marker), hide_parameters=False
        )

    app.add_api_route("/_test_database_failure", fail, methods=["GET"], include_in_schema=False)
    try:
        response = await client.get("/_test_database_failure")
    finally:
        app.router.routes.pop()
    assert response.status_code == 500 and response.json()["code"] == "internal_error"
    logs = caplog.text + capfd.readouterr().out
    assert marker not in response.text + logs
    assert "unhandled_database_error" in logs and "DBAPIError" in logs
    engine = create_lks_engine("postgresql+asyncpg://test@localhost/test")
    assert engine.sync_engine.hide_parameters is True
    await engine.dispose()


async def test_local_file_survives_new_adapter_instance_and_rejects_escape(tmp_path):
    content = b"%PDF-synthetic"
    key = "statements/test/version/document.pdf"
    await LocalStatementFiles(tmp_path).put(key, content, "application/pdf")
    assert (tmp_path / key).read_bytes() == content
    await LocalStatementFiles(tmp_path).put(key, content, "application/pdf")
    assert (tmp_path / key).read_bytes() == content and not list(tmp_path.rglob("*.tmp"))
    with pytest.raises(ApiError):
        await LocalStatementFiles(tmp_path).put("../outside.pdf", content, "application/pdf")


async def test_real_s3_sdk_request_and_readback_contract_without_network():
    test_credentials = uuid4().hex
    client = boto3.client(
        "s3",
        region_name="us-east-1",
        aws_access_key_id=test_credentials,
        aws_secret_access_key=test_credentials,
    )
    content = b"%PDF-synthetic"
    with Stubber(client) as stub:
        stub.add_response(
            "put_object",
            {"ETag": '"test-etag"'},
            {
                "Bucket": "local-test",
                "Key": "statements/doc.pdf",
                "Body": content,
                "ContentType": "application/pdf",
            },
        )
        stub.add_response(
            "get_object",
            {"Body": StreamingBody(BytesIO(content), len(content)), "ContentLength": len(content)},
            {
                "Bucket": "local-test",
                "Key": "statements/doc.pdf",
            },
        )
        stub.add_response(
            "delete_object",
            {},
            {"Bucket": "local-test", "Key": "statements/doc.pdf"},
        )
        await S3StatementFiles(client, "local-test").put("statements/doc.pdf", content, "application/pdf")
        assert await S3StatementFiles(client, "local-test").get("statements/doc.pdf") == content
        await S3StatementFiles(client, "local-test").delete("statements/doc.pdf")
        stub.assert_no_pending_responses()
    client.close()


@pytest.mark.parametrize("ack", [True, False])
async def test_amqp_requires_persistent_routable_confirmation(ack):
    exchange = AsyncMock()
    exchange.publish.return_value = Basic.Ack() if ack else Basic.Nack()
    envelope = {"specversion": "1.0", "type": "statement.formed", "id": str(uuid4()), "data": {"version": 1}}
    publisher = AmqpStatementPublisher(exchange)
    if ack:
        await publisher.publish(envelope)
    else:
        with pytest.raises(ApiError) as error:
            await publisher.publish(envelope)
        assert error.value.code == "statement_publish_unconfirmed"
    message = exchange.publish.call_args.args[0]
    assert json.loads(message.body) == envelope and message.message_id == envelope["id"]
    assert message.content_type == "application/cloudevents+json" and message.delivery_mode == 2
    assert exchange.publish.call_args.kwargs["mandatory"] is True
    assert exchange.publish.call_args.kwargs["routing_key"] == "statement.formed"


async def test_unconfigured_files_never_reports_success():
    from app.integrations.statement_contracts import UnconfiguredStatementFiles

    with pytest.raises(ApiError) as error:
        await UnconfiguredStatementFiles().put("test.pdf", b"pdf", "application/pdf")
    assert error.value.status_code == 503 and error.value.code == "statement_files_unavailable"
