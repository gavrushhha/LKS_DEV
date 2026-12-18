"""Проверки политик загрузки, байтов и отказов S3 для справок."""

import base64
import io
import json
from uuid import uuid4

import boto3
import pytest
from botocore.config import Config
from botocore.response import StreamingBody
from botocore.stub import Stubber
from pydantic import SecretStr

from app.core.config import settings
from app.core.errors import ApiError
from app.integrations.sick_leave_files import S3SickLeaveFiles


@pytest.fixture
def files(monkeypatch):
    """Подменить только транспорт S3, сохранив настоящую подпись и валидацию."""
    client = boto3.client(
        "s3",
        region_name="us-east-1",
        aws_access_key_id="key",
        aws_secret_access_key="secret",  # noqa: S106
        config=Config(signature_version="s3v4"),
    )
    monkeypatch.setattr(settings, "sick_leave_s3_bucket", "sick-leaves-test")
    adapter = S3SickLeaveFiles()
    monkeypatch.setattr(adapter, "_client", lambda: client)
    yield adapter, client
    client.close()


async def test_upload_policy_limits_key_mime_size_and_expiry(files):
    """Проверить, что подписанная форма разрешает ровно один файл и размер."""
    adapter, _ = files
    file_id = uuid4()
    form = await adapter.upload_form(file_id, "application/pdf", 12)
    policy = json.loads(base64.b64decode(form.fields["policy"]))
    assert form.expires_in == 900
    assert {"key": f"sick-leaves/uploads/{file_id}"} in policy["conditions"]
    assert {"Content-Type": "application/pdf"} in policy["conditions"]
    assert ["content-length-range", 12, 12] in policy["conditions"]
    assert form.fields["x-amz-signature"]


@pytest.mark.parametrize(
    "media_type,content",
    [
        ("application/pdf", b"%PDF-1.7\ntest"),
        ("image/png", b"\x89PNG\r\n\x1a\ntest"),
        ("image/jpeg", b"\xff\xd8\xfftest"),
    ],
)
async def test_verified_bytes_are_copied_to_separate_key(files, media_type, content):
    """Сохранять проверенные байты в ключ, недоступный подписанной форме."""
    adapter, client = files
    file_id = uuid4()
    body = StreamingBody(io.BytesIO(content), len(content))
    with Stubber(client) as stub:
        stub.add_response(
            "get_object",
            {"Body": body, "ContentLength": len(content), "ContentType": media_type},
            {"Bucket": "sick-leaves-test", "Key": f"sick-leaves/uploads/{file_id}"},
        )
        stub.add_response(
            "put_object",
            {},
            {
                "Bucket": "sick-leaves-test",
                "Key": f"sick-leaves/submitted/{file_id}",
                "Body": content,
                "ContentType": media_type,
                "IfNoneMatch": "*",
            },
        )
        await adapter.seal(file_id, media_type, len(content))
        stub.assert_no_pending_responses()
    assert body._raw_stream.closed


@pytest.mark.parametrize("same_content", [True, False])
async def test_retry_after_storage_write_cannot_replace_verified_file(files, same_content):
    """После неоднозначного результата записи повторять только те же байты."""
    adapter, client = files
    file_id = uuid4()
    content = b"%PDF-1.7\ntest"
    stored = content if same_content else b"%PDF-1.7\nother"[: len(content)]
    with Stubber(client) as stub:
        stub.add_response(
            "get_object",
            {
                "Body": StreamingBody(io.BytesIO(content), len(content)),
                "ContentLength": len(content),
                "ContentType": "application/pdf",
            },
            {"Bucket": "sick-leaves-test", "Key": f"sick-leaves/uploads/{file_id}"},
        )
        stub.add_client_error("put_object", service_error_code="PreconditionFailed", http_status_code=412)
        stub.add_response(
            "get_object",
            {
                "Body": StreamingBody(io.BytesIO(stored), len(stored)),
                "ContentLength": len(stored),
                "ContentType": "application/pdf",
            },
            {"Bucket": "sick-leaves-test", "Key": f"sick-leaves/submitted/{file_id}"},
        )
        if same_content:
            await adapter.seal(file_id, "application/pdf", len(content))
        else:
            with pytest.raises(ApiError) as error:
                await adapter.seal(file_id, "application/pdf", len(content))
            assert error.value.code == "sick_leave_file_conflict"
        stub.assert_no_pending_responses()


@pytest.mark.parametrize(
    "content,size,media_type",
    [
        (b"not a pdf!!!", 12, "application/pdf"),
        (b"%PDF-1.7\ntest", 14, "application/pdf"),
        (b"%PDF-1.7\ntest", 12, "image/png"),
    ],
)
async def test_invalid_file_is_not_copied(files, content, size, media_type):
    """Отклонить несовпадение содержимого, размера или MIME без записи финального файла."""
    adapter, client = files
    body = StreamingBody(io.BytesIO(content), len(content))
    with Stubber(client) as stub:
        stub.add_response(
            "get_object", {"Body": body, "ContentLength": len(content), "ContentType": "application/pdf"}
        )
        with pytest.raises(ApiError) as error:
            await adapter.seal(uuid4(), media_type, size)
        assert error.value.status_code == 409
        stub.assert_no_pending_responses()
    assert body._raw_stream.closed


@pytest.mark.parametrize(
    "code,status,expected", [("NoSuchKey", 404, 409), ("AccessDenied", 403, 503), ("InternalError", 500, 503)]
)
async def test_s3_failures_are_safe_problem_errors(files, code, status, expected):
    """Различить незагруженный файл и отказ хранилища."""
    adapter, client = files
    with Stubber(client) as stub:
        stub.add_client_error("get_object", service_error_code=code, http_status_code=status)
        with pytest.raises(ApiError) as error:
            await adapter.seal(uuid4(), "application/pdf", 12)
        assert error.value.status_code == expected


async def test_missing_storage_configuration(monkeypatch):
    """Не использовать случайные учётные данные машины вместо явной конфигурации."""
    monkeypatch.setattr(settings, "sick_leave_s3_bucket", "")
    monkeypatch.setattr(settings, "sick_leave_s3_access_key", SecretStr(""))
    with pytest.raises(ApiError) as error:
        await S3SickLeaveFiles().upload_form(uuid4(), "application/pdf", 12)
    assert error.value.status_code == 503


@pytest.mark.parametrize(
    "media_type,content",
    [
        ("application/pdf", b"%PDF-test123"),
        ("image/png", b"\x89PNG\r\n\x1a\ntest"),
        ("image/jpeg", b"\xff\xd8\xfftest"),
    ],
)
async def test_download_reads_only_sealed_object(files, media_type, content):
    """Скачивать только проверенную копию с точными ожидаемыми метаданными."""
    adapter, client = files
    file_id = uuid4()
    body = StreamingBody(io.BytesIO(content), len(content))
    with Stubber(client) as stub:
        stub.add_response(
            "get_object",
            {"Body": body, "ContentLength": len(content), "ContentType": media_type},
            {"Bucket": "sick-leaves-test", "Key": f"sick-leaves/submitted/{file_id}"},
        )
        assert await adapter.download(file_id, media_type, len(content)) == content
        stub.assert_no_pending_responses()
    assert body._raw_stream.closed


async def test_missing_submitted_file_returns_not_found(files):
    """Не выдавать ссылку и не подменять отсутствие отправленного файла ошибкой черновика."""
    adapter, client = files
    with Stubber(client) as stub:
        stub.add_client_error("get_object", service_error_code="NoSuchKey", http_status_code=404)
        with pytest.raises(ApiError) as error:
            await adapter.download(uuid4(), "application/pdf", 12)
        assert error.value.status_code == 404
