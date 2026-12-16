"""Проверки ошибок S3 при подтверждении загруженного файла."""

from uuid import uuid4

import boto3
import pytest
from botocore.stub import Stubber

from app.api.v1 import theses
from app.core.errors import ApiError


@pytest.mark.parametrize(("status", "expected"), [(404, 409), (403, 503), (500, 503)])
def test_head_object_failures(monkeypatch, status, expected):
    """Различать отсутствующий файл и недоступное хранилище."""
    monkeypatch.setattr(theses.settings, "thesis_s3_bucket", "test-bucket")
    client = boto3.client(
        "s3",
        region_name="us-east-1",
        aws_access_key_id="key",
        aws_secret_access_key="secret",  # noqa: S106
    )
    file_id = uuid4()
    with Stubber(client) as stub:
        stub.add_client_error(
            "head_object",
            service_error_code=str(status),
            http_status_code=status,
            expected_params={"Bucket": "test-bucket", "Key": f"theses/{file_id}"},
        )
        monkeypatch.setattr(theses, "_s3_client", lambda: client)
        with pytest.raises(ApiError) as error:
            theses._confirm_object(file_id)
        assert error.value.status_code == expected
        stub.assert_no_pending_responses()


def test_presigned_upload_and_confirm_over_http(monkeypatch):
    """Проверить реальный HTTP-обмен и условие запрета перезаписи."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from urllib.parse import urlsplit

    import httpx
    from pydantic import SecretStr

    objects = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _format, *args):
            pass

        def do_PUT(self):
            key = urlsplit(self.path).path
            content = self.rfile.read(int(self.headers["Content-Length"]))
            if self.headers.get("If-None-Match") != "*" or key in objects:
                self.send_response(412)
            else:
                objects[key] = content
                self.send_response(200)
            self.end_headers()

        def do_HEAD(self):
            self.send_response(200 if urlsplit(self.path).path in objects else 404)
            self.end_headers()

        def do_GET(self):
            content = objects.get(urlsplit(self.path).path)
            self.send_response(200 if content is not None else 404)
            self.end_headers()
            if content is not None:
                self.wfile.write(content)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setattr(theses.settings, "thesis_s3_bucket", "test-bucket")
        monkeypatch.setattr(
            theses.settings, "thesis_s3_endpoint_url", f"http://127.0.0.1:{server.server_port}"
        )
        monkeypatch.setattr(theses.settings, "thesis_s3_access_key", SecretStr("key"))
        monkeypatch.setattr(theses.settings, "thesis_s3_secret_key", SecretStr("secret"))
        file_id = uuid4()
        upload_url = theses._sign("put_object", file_id)
        with httpx.Client(trust_env=False) as client:
            assert (
                client.put(upload_url, content=b"version one", headers={"If-None-Match": "*"}).status_code
                == 200
            )
            theses._confirm_object(file_id)
            assert (
                client.put(upload_url, content=b"overwrite", headers={"If-None-Match": "*"}).status_code
                == 412
            )
            download_url = theses._sign("get_object", file_id)
            assert client.get(download_url).content == b"version one"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
