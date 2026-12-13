"""Проверки повторов, ограничений времени и чтения ключей identity."""

import asyncio

import httpx
import pytest

from app.integrations.http import ExternalHttpClient, ExternalServiceUnavailable
from app.integrations.identity import IdentityClient


async def test_get_retries_transient_failures_then_succeeds(monkeypatch):
    attempts = []

    async def handler(request):
        attempts.append(request)
        return httpx.Response(503 if len(attempts) < 3 else 200, json={"keys": []})

    monkeypatch.setattr("app.integrations.identity.settings.identity_jwks_url", "https://identity.test/keys")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        identity = IdentityClient(ExternalHttpClient(client))
        assert await identity.fetch_jwks() == {"keys": []}
    assert len(attempts) == 3


async def test_get_does_not_retry_client_errors():
    attempts = []

    async def handler(request):
        attempts.append(request)
        return httpx.Response(403)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert (await ExternalHttpClient(client).get("https://access.test/")).status_code == 403
    assert len(attempts) == 1


async def test_get_total_timeout_and_exhausted_retries():
    async def slow(request):
        await asyncio.sleep(0.1)
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as client:
        with pytest.raises(ExternalServiceUnavailable):
            await ExternalHttpClient(client).get("https://identity.test/", timeout_seconds=0.01)

    async def down(request):
        return httpx.Response(503)

    async with httpx.AsyncClient(transport=httpx.MockTransport(down)) as client:
        with pytest.raises(ExternalServiceUnavailable):
            await ExternalHttpClient(client).get("https://identity.test/")


@pytest.mark.parametrize("body", [{"keys": "invalid"}, [], {"other": []}])
async def test_identity_rejects_bad_jwks(monkeypatch, body):
    monkeypatch.setattr("app.integrations.identity.settings.identity_jwks_url", "https://identity.test/keys")
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=body))
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(ExternalServiceUnavailable):
            await IdentityClient(ExternalHttpClient(client)).fetch_jwks()


async def test_write_never_retries_when_service_fails():
    attempts = []

    async def handler(request):
        attempts.append(request)
        raise httpx.ReadTimeout("no response", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ExternalServiceUnavailable):
            await ExternalHttpClient(client).request(
                "POST", "https://files.test/", timeout_seconds=30, content=b"data"
            )
    assert len(attempts) == 1


async def test_transport_failure_has_bounded_retries():
    attempts = []

    async def handler(request):
        attempts.append(request)
        raise httpx.ConnectError("unavailable", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ExternalServiceUnavailable):
            await ExternalHttpClient(client).get("https://identity.test/")
    assert len(attempts) == 3
