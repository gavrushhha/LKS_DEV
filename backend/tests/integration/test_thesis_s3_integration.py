"""Проверка загрузки и защиты файлов в выделенном S3-хранилище."""

import os
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.api.v1 import theses

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_presigned_upload_in_test_bucket(monkeypatch):
    """Загрузить файл, запретить перезапись и проверить скачивание."""
    bucket = os.getenv("LKS_T21_S3_TEST_BUCKET", "")
    endpoint = os.getenv("LKS_T21_S3_TEST_ENDPOINT", "")
    access_key = os.getenv("LKS_T21_S3_TEST_ACCESS_KEY", "")
    secret_key = os.getenv("LKS_T21_S3_TEST_SECRET_KEY", "")
    if not all((bucket, endpoint, access_key, secret_key)):
        pytest.skip("Укажите настройки выделенного тестового S3-хранилища")
    if not bucket.endswith("-test"):
        pytest.fail("Разрешён только выделенный тестовый bucket с суффиксом -test")
    monkeypatch.setattr(theses.settings, "thesis_s3_bucket", bucket)
    monkeypatch.setattr(theses.settings, "thesis_s3_endpoint_url", endpoint)
    monkeypatch.setattr(theses.settings, "thesis_s3_access_key", SecretStr(access_key))
    monkeypatch.setattr(theses.settings, "thesis_s3_secret_key", SecretStr(secret_key))
    file_id = uuid4()
    upload_url = theses._sign("put_object", file_id)
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=10) as client:
            first = await client.put(upload_url, content=b"test version", headers={"If-None-Match": "*"})
            assert first.status_code == 200
            theses._confirm_object(file_id)
            duplicate = await client.put(upload_url, content=b"overwrite", headers={"If-None-Match": "*"})
            assert duplicate.status_code in {409, 412}
            downloaded = await client.get(theses._sign("get_object", file_id))
            assert downloaded.status_code == 200 and downloaded.content == b"test version"
    finally:
        client = theses._s3_client()
        try:
            client.delete_object(Bucket=bucket, Key=f"theses/{file_id}")
        finally:
            client.close()
