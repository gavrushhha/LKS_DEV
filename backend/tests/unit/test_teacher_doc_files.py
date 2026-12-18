"""Проверки валидации байтов и повторов S3-записи вложений документа."""

import io
from uuid import uuid4

import boto3
import pytest
from botocore.config import Config
from botocore.response import StreamingBody
from botocore.stub import Stubber

from app.core.config import settings
from app.core.errors import ApiError
from app.integrations.teacher_doc_files import S3TeacherDocFiles


@pytest.fixture
def files(monkeypatch):
    """Подменить только транспорт S3, сохранив штатный код хранилища."""
    client = boto3.client(
        "s3",
        region_name="us-east-1",
        aws_access_key_id="key",
        aws_secret_access_key="secret",  # noqa: S106
        config=Config(signature_version="s3v4"),
    )
    adapter = S3TeacherDocFiles()
    monkeypatch.setattr(settings, "teacher_docs_s3_bucket", "docs-test")
    monkeypatch.setattr(adapter, "_client", lambda: client)
    yield adapter, client
    client.close()


@pytest.mark.parametrize(
    "metadata",
    [
        {"ContentLength": 4, "ContentType": "text/plain"},
        {"ContentLength": 3, "ContentType": "application/pdf"},
    ],
)
async def test_mismatch_never_creates_protected_copy(files, metadata):
    """Отклонить размер и MIME, отличающиеся от параметров созданного вложения."""
    adapter, client = files
    body = StreamingBody(io.BytesIO(b"abc"), 3)
    with Stubber(client) as stub:
        stub.add_response("get_object", metadata | {"Body": body})
        with pytest.raises(ApiError) as error:
            await adapter.seal(uuid4(), "text/plain", 3)
        assert error.value.code == "doc_file_invalid"
        stub.assert_no_pending_responses()
    assert body._raw_stream.closed


@pytest.mark.parametrize("same", [True, False])
async def test_interrupted_seal_can_only_repeat_same_content(files, same):
    """Исключить перезапись подтверждённого файла после отмены или потери ответа S3."""
    adapter, client = files
    content = b"abc"
    original = content if same else b"xyz"
    with Stubber(client) as stub:
        stub.add_response(
            "get_object",
            {"ContentLength": 3, "ContentType": "text/plain", "Body": StreamingBody(io.BytesIO(content), 3)},
        )
        stub.add_client_error("put_object", service_error_code="PreconditionFailed", http_status_code=412)
        stub.add_response(
            "get_object",
            {"ContentLength": 3, "ContentType": "text/plain", "Body": StreamingBody(io.BytesIO(original), 3)},
        )
        if same:
            await adapter.seal(uuid4(), "text/plain", 3)
        else:
            with pytest.raises(ApiError) as error:
                await adapter.seal(uuid4(), "text/plain", 3)
            assert error.value.code == "doc_file_conflict"
        stub.assert_no_pending_responses()


@pytest.mark.parametrize("code,status,expected", [("NoSuchKey", 404, 404), ("AccessDenied", 403, 503)])
async def test_download_errors_have_safe_status(files, code, status, expected):
    """Вернуть контролируемую ошибку отсутствующего файла или отказа хранилища."""
    adapter, client = files
    with Stubber(client) as stub:
        stub.add_client_error("get_object", service_error_code=code, http_status_code=status)
        with pytest.raises(ApiError) as error:
            await adapter.download(uuid4(), "text/plain", 3)
        assert error.value.status_code == expected
