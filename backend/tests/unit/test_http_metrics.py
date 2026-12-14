"""Проверка ограниченных меток RED-показателей."""

from prometheus_client import generate_latest

from app.core.http_metrics import observe_dependency, observe_http, registry


def test_http_metrics_record_status_and_bounded_labels() -> None:
    """Учесть ответ и не сохранять переданный идентификатор или неизвестный метод."""
    observe_http("/api/v1/statements/{statement_id}", "untrusted-method", 503, 0.125)
    output = generate_latest(registry).decode()
    assert 'operation="statements"' in output
    assert 'method="OTHER"' in output
    assert 'status_class="5xx"' in output
    assert "lks_http_request_duration_seconds_bucket" in output
    assert "untrusted-method" not in output
    assert "statement_id" not in output


def test_dependency_metrics_include_transport_failure() -> None:
    """Зафиксировать сетевую ошибку без адреса и содержимого запроса."""
    observe_dependency("GET", None, 0.1)
    output = generate_latest(registry).decode()
    assert 'status_class="error"' in output
    assert "lks_dependency_request_duration_seconds_bucket" in output


def test_schedule_subroutes_are_classified_with_bounded_label() -> None:
    """Учесть карточку расписания без сохранения параметра маршрута."""
    labels = {"operation": "schedule", "method": "GET", "status_class": "5xx"}
    before = registry.get_sample_value("lks_http_requests_total", labels) or 0
    observe_http("/api/v1/schedule/{entry_id}", "GET", 500, 0.1)
    assert registry.get_sample_value("lks_http_requests_total", labels) == before + 1
