"""Структурные логи (structlog)."""

import json
import logging
import re
import sys
from collections.abc import MutableMapping
from typing import Any, cast

import structlog

_FILE_QUERY = re.compile(r"(/(?:api/v1/)?statements/files/[^?\s\"'<>]+)\?[^\s\"'<>]*")


def _redact_file_urls(value: object) -> object:
    if isinstance(value, str):
        if value.startswith(("http://", "https://", "/")) and "/statements/files/" in value:
            return value.partition("?")[0]
        return _FILE_QUERY.sub(r"\1", value)
    if isinstance(value, dict):
        return {key: _redact_file_urls(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_redact_file_urls(item) for item in value]
    return value


def _redact_file_event(
    logger: object, method_name: str, event_dict: MutableMapping[str, Any]
) -> dict[str, Any]:
    return cast(dict[str, Any], _redact_file_urls(event_dict))


class RequestTargetFilter(logging.Filter):
    """Удаление всей query из штатных HTTP request-target до форматирования записи."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Сохранить метод, путь, клиент, HTTP и статус, исключив параметры ссылки."""
        args = record.args
        if isinstance(args, tuple) and len(args) == 5:
            index = None
            if record.name == "uvicorn.access":
                index = 2
            elif (
                record.name == "httpx"
                and isinstance(record.msg, str)
                and record.msg.startswith("HTTP Request:")
            ):
                index = 1
            if index is not None:
                cleaned = list(args)
                cleaned[index] = str(args[index]).partition("?")[0]
                record.args = tuple(cleaned)
        return True


class JsonFormatter(logging.Formatter):
    """Форматирует записи стандартного logging и уже готовые записи structlog."""

    def format(self, record: logging.LogRecord) -> str:
        message = record.getMessage()
        try:
            payload = json.loads(message)
        except (ValueError, TypeError):
            payload = None
        if not isinstance(payload, dict):
            payload = {"event": message, "level": record.levelname.lower(), "logger": record.name}
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(_redact_file_urls(payload), ensure_ascii=False, default=str)


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    return cast(structlog.stdlib.BoundLogger, structlog.get_logger(name))


def configure_logging(level: str = "INFO") -> None:
    numeric_level = logging.getLevelNamesMapping().get(level.upper(), logging.INFO)
    logging.basicConfig(format="%(message)s", stream=sys.stdout, level=numeric_level, force=True)
    for handler in logging.getLogger().handlers:
        handler.addFilter(RequestTargetFilter())
        handler.setFormatter(JsonFormatter())
    # Транспорт пишет кадры сообщений, SASL и ответы брокера даже из дочерних логгеров.
    # Диагностику отказов без тела сообщения ведут сами отправщики.
    for name in ("aiokafka", "aiormq", "aio_pika"):
        transport = logging.getLogger(name)
        transport.handlers = [logging.NullHandler()]
        transport.propagate = False
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
    for name in ("uvicorn.access", "httpx"):
        target_logger = logging.getLogger(name)
        if not any(isinstance(item, RequestTargetFilter) for item in target_logger.filters):
            target_logger.addFilter(RequestTargetFilter())
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            _redact_file_event,
            structlog.processors.JSONRenderer(ensure_ascii=False),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(numeric_level),
        cache_logger_on_first_use=True,
    )
