"""Проверка безопасной трассировки и передачи контекста."""

import httpx
import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import SecretStr, ValidationError

from app.core.config import Settings
from app.integrations.http import ExternalHttpClient
from app.main import app


@pytest.mark.parametrize(
    "endpoint", ["http://user:pass@example.invalid/v1/traces", "https://example.invalid/?token=x"]
)
def test_collector_url_rejects_embedded_credentials(endpoint: str) -> None:
    """Отклонить адреса коллектора с паролем или параметрами."""
    with pytest.raises(ValidationError):
        Settings(otel_traces_endpoint=endpoint, _env_file=None)


def test_stage_collector_requires_tls() -> None:
    """Не разрешить открытый OTLP HTTP для рабочего окружения."""
    with pytest.raises(ValidationError):
        Settings(
            app_env="stage",
            lks_db_dsn=SecretStr("postgresql+asyncpg://user:pass@db/lks"),
            otel_traces_endpoint="http://collector.invalid/v1/traces",
            _env_file=None,
        )


async def test_http_trace_uses_parent_and_excludes_request_data(client, monkeypatch) -> None:
    """Сохранить родительский trace ID без URL и тела запроса."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(app.state, "tracing_provider", provider, raising=False)
    parent = "00-11111111111111111111111111111111-2222222222222222-01"
    response = await client.get("/health?secret=synthetic-secret", headers={"traceparent": parent})
    assert response.status_code == 200
    (span,) = exporter.get_finished_spans()
    assert f"{span.context.trace_id:032x}" == "1" * 32
    assert span.parent is not None and f"{span.parent.span_id:016x}" == "2" * 16
    assert dict(span.attributes or {}) == {"http.response.status_code": 200}
    assert "synthetic-secret" not in str(span.attributes)
    provider.shutdown()


async def test_outgoing_trace_context_is_forwarded_without_baggage() -> None:
    """Передать только стандартный traceparent при активной трассе."""
    seen = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    provider = TracerProvider()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        with provider.get_tracer("test").start_as_current_span("synthetic"):
            await ExternalHttpClient(http).get("https://example.invalid/test")
    assert seen[0].headers["traceparent"].startswith("00-")
    assert "baggage" not in seen[0].headers
    provider.shutdown()
