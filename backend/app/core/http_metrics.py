"""RED-показатели HTTP без идентификаторов и параметров запросов."""

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

registry = CollectorRegistry()
requests = Counter(
    "lks_http_requests_total",
    "Количество завершённых HTTP-запросов.",
    ("operation", "method", "status_class"),
    registry=registry,
)
duration = Histogram(
    "lks_http_request_duration_seconds",
    "Длительность HTTP-запроса до формирования заголовков ответа.",
    ("operation", "method"),
    registry=registry,
)
schedule_duration = Histogram(
    "lks_schedule_http_request_duration_seconds",
    "Длительность ответа расписания по состоянию кэша.",
    ("cache_status",),
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 0.8, 1, 1.5, 2.5, 5, float("inf")),
    registry=registry,
)
dependency_requests = Counter(
    "lks_dependency_requests_total",
    "Количество попыток обращения к внешнему HTTP-сервису.",
    ("method", "status_class"),
    registry=registry,
)
dependency_duration = Histogram(
    "lks_dependency_request_duration_seconds",
    "Длительность одной попытки внешнего HTTP-запроса.",
    ("method",),
    registry=registry,
)
outbox_pending = Gauge("lks_outbox_pending", "Число ожидающих событий.", ("queue",), registry=registry)
outbox_oldest = Gauge(
    "lks_outbox_oldest_seconds", "Возраст самого старого ожидающего события.", ("queue",), registry=registry
)
outbox_sample_ok = Gauge(
    "lks_outbox_sample_ok", "Последний снимок очереди успешен и не устарел.", ("queue",), registry=registry
)
outbox_last_success = Gauge(
    "lks_outbox_last_success_timestamp_seconds",
    "Время последнего успешного чтения очереди по часам API.",
    ("queue",),
    registry=registry,
)
source_timestamp = Gauge(
    "lks_schedule_source_timestamp_seconds", "Время актуальности источника.", registry=registry
)
source_known = Gauge(
    "lks_schedule_source_status_known", "Актуальность источника известна.", registry=registry
)
source_reads = Counter(
    "lks_schedule_read_attempts_total",
    "Попытки чтения через circuit breaker.",
    ("outcome",),
    registry=registry,
)
breaker_open = Gauge("lks_schedule_circuit_open", "Circuit breaker открыт.", registry=registry)


def observe_http(path: str, method: str, status: int, elapsed: float, cache_status: str = "unknown") -> None:
    """Учесть только заранее определённые группы маршрутов."""
    if path == "/api/v1/schedule" or path.startswith("/api/v1/schedule/"):
        operation = "schedule"
    elif path.endswith("/summary"):
        operation = "summary"
    elif path.startswith("/api/v1/statements"):
        operation = "statements"
    elif path.startswith("/api/v1/gradebook"):
        operation = "gradebook"
    elif path.startswith("/api/v1/journal/") and path.endswith("/grades:bulk"):
        operation = "grades_bulk"
    elif path.startswith("/api/v1/journal/") and path.endswith("/attendance:bulk"):
        operation = "attendance_bulk"
    elif path.startswith("/api/v1/journal"):
        operation = "journal"
    elif path.startswith("/api/v1/"):
        operation = "other_api"
    else:
        return
    safe_method = method if method in {"GET", "POST", "PUT", "PATCH", "DELETE"} else "OTHER"
    status_class = f"{status // 100}xx" if 100 <= status <= 599 else "other"
    requests.labels(operation, safe_method, status_class).inc()
    duration.labels(operation, safe_method).observe(max(0.0, elapsed))
    if operation == "schedule" and status in {200, 304} and cache_status in {"hit", "miss", "stale"}:
        schedule_duration.labels(cache_status).observe(max(0.0, elapsed))


def observe_dependency(method: str, status: int | None, elapsed: float) -> None:
    """Учесть одну внешнюю HTTP-попытку без адреса и содержимого."""
    safe_method = method if method in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"} else "OTHER"
    status_class = f"{status // 100}xx" if status is not None and 100 <= status <= 599 else "error"
    dependency_requests.labels(safe_method, status_class).inc()
    dependency_duration.labels(safe_method).observe(max(0.0, elapsed))
