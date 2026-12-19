"""Общий HTTP-транспорт чтения для внешних сервисов."""

import asyncio
from time import monotonic
from typing import Any

import httpx
from opentelemetry import trace
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from app.core.http_metrics import observe_dependency


class ExternalServiceUnavailable(Exception):
    """Внешний сервис не ответил в пределах бюджета запроса."""


class ExternalHttpClient:
    """Переиспользовать соединения и повторять только безопасные запросы чтения."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def get(self, url: str, *, timeout_seconds: float = 10.0) -> httpx.Response:
        """Выполнить запрос чтения за общий ограниченный срок."""
        return await self.request("GET", url, timeout_seconds=timeout_seconds)

    async def request(
        self, method: str, url: str, *, timeout_seconds: float = 10.0, **kwargs: Any
    ) -> httpx.Response:
        """Повторять только GET и HEAD; запросы записи выполняются не более одного раза."""
        if timeout_seconds <= 0:
            raise ValueError("timeout must be positive")
        attempts = 3 if method.upper() in {"GET", "HEAD"} else 1
        if trace.get_current_span().get_span_context().is_valid:
            headers = httpx.Headers(kwargs.pop("headers", None))
            carrier: dict[str, str] = {}
            TraceContextTextMapPropagator().inject(carrier)
            if "traceparent" in carrier:
                headers["traceparent"] = carrier["traceparent"]
            kwargs["headers"] = headers
        try:
            async with asyncio.timeout(timeout_seconds):
                for attempt in range(attempts):
                    started = monotonic()
                    status: int | None = None
                    try:
                        response = await self._client.request(
                            method,
                            url,
                            timeout=httpx.Timeout(timeout_seconds, connect=min(2.0, timeout_seconds)),
                            **kwargs,
                        )
                        status = response.status_code
                        if response.status_code not in (502, 503, 504) or attempts == 1:
                            return response
                    except httpx.TransportError as exc:
                        if attempt == attempts - 1:
                            raise ExternalServiceUnavailable("external service unavailable") from exc
                    finally:
                        observe_dependency(method.upper(), status, monotonic() - started)
                    if attempt < attempts - 1:
                        await asyncio.sleep(0.1 * (2**attempt))
                raise ExternalServiceUnavailable("external service unavailable")
        except (TimeoutError, httpx.InvalidURL) as exc:
            raise ExternalServiceUnavailable("external service unavailable") from exc
