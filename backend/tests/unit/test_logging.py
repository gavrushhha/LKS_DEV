"""Проверка готового JSON без capability query в штатных HTTP логах."""

import json
import logging
from contextlib import redirect_stdout
from io import StringIO
from uuid import uuid4

import httpx
import pytest
import structlog

from app.core.logging import configure_logging, get_logger


@pytest.fixture
def configured_logging():
    """Восстановить глобальные обработчики после проверки настоящей конфигурации."""
    root = logging.getLogger()
    previous_handlers, previous_level = root.handlers[:], root.level
    names = ("uvicorn", "uvicorn.error", "uvicorn.access", "httpx")
    previous = {
        name: (
            logging.getLogger(name).handlers[:],
            logging.getLogger(name).filters[:],
            logging.getLogger(name).propagate,
            logging.getLogger(name).level,
        )
        for name in names
    }
    config = structlog.get_config().copy()
    logging.getLogger("httpx").setLevel(logging.INFO)
    yield
    for handler in root.handlers:
        handler.close()
    root.handlers, root.level = previous_handlers, previous_level
    for name, (handlers, filters, propagate, level) in previous.items():
        logger = logging.getLogger(name)
        logger.handlers, logger.filters, logger.propagate, logger.level = handlers, filters, propagate, level
    structlog.configure(**config)


@pytest.mark.parametrize(
    "query",
    ["token={marker}", "other=1&token={marker}&token={marker}", "%74oken={marker}&%2574oken={marker}"],
)
def test_uvicorn_access_record_removes_entire_query_before_json(configured_logging, query):
    marker = "synthetic_capability_marker"
    path = f"/api/v1/statements/files/{uuid4()}"
    logger = logging.getLogger("uvicorn.access")
    record = logger.makeRecord(
        logger.name,
        logging.INFO,
        "synthetic.py",
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:1234", "GET", path + "?" + query.format(marker=marker), "1.1", 200),
        None,
    )
    stream = StringIO()
    with redirect_stdout(stream):
        configure_logging()
        logger.handle(record)
    output = stream.getvalue()
    payload = json.loads(output)
    assert marker not in output and "?" not in output and "token" not in output
    assert record.args[2] == path
    assert payload == {
        "event": f'127.0.0.1:1234 - "GET {path} HTTP/1.1" 200',
        "level": "info",
        "logger": "uvicorn.access",
    }


def test_httpx_and_structlog_file_urls_do_not_leak_query(configured_logging):
    marker = "synthetic_nested_capability_marker"
    path = f"/api/v1/statements/files/{uuid4()}"
    url = "http://test" + path + "?%74oken=" + marker + "&token=" + marker
    stream = StringIO()
    with redirect_stdout(stream):
        configure_logging()
        logging.getLogger("httpx").info(
            'HTTP Request: %s %s "%s %d %s"', "GET", httpx.URL(url), "HTTP/1.1", 200, "OK"
        )
        get_logger("app.files").info(
            "file_issued",
            download_url=url,
            nested={"url": url, "urls": (url,)},
            message="GET " + url + " HTTP/1.1",
            status=200,
        )
    output = stream.getvalue()
    assert marker not in output and "?" not in output and "%74oken" not in output
    records = [json.loads(line) for line in output.splitlines()]
    assert records[0]["event"] == f'HTTP Request: GET http://test{path} "HTTP/1.1 200 OK"'
    assert records[1]["event"] == "file_issued" and records[1]["status"] == 200
    assert records[1]["download_url"] == "http://test" + path
    assert records[1]["nested"]["url"] == "http://test" + path
    assert records[1]["nested"]["urls"] == ["http://test" + path]
    assert records[1]["message"] == "GET http://test" + path + " HTTP/1.1"
