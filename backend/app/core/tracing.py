"""Трассировка HTTP без тел запросов, URL и заголовков авторизации."""

from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor


def create_tracing_provider(endpoint: str) -> TracerProvider | None:
    """Включить экспорт только при явно заданном адресе коллектора."""
    if not endpoint:
        return None
    provider = TracerProvider(resource=Resource.create({"service.name": "lks-education"}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
    return provider
