"""Проверки защитных условий запуска контрактного тестирования."""

from unittest.mock import Mock

import pytest

from scripts import run_schemathesis


@pytest.mark.parametrize(
    "url", ["https://example.invalid", "http://user:pass@localhost", "http://localhost/x"]
)
def test_refuses_nonlocal_or_credentialed_target(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    """Отклонить внешние адреса, путь и учётные данные до запуска процесса."""
    monkeypatch.setenv("LKS_SCHEMATHESIS_DISPOSABLE", "synthetic")
    monkeypatch.setenv("LKS_SCHEMATHESIS_TOKEN", "synthetic-token")
    monkeypatch.setenv("LKS_SCHEMATHESIS_URL", url)
    runner = Mock()
    monkeypatch.setattr(run_schemathesis.subprocess, "call", runner)
    with pytest.raises(SystemExit):
        run_schemathesis.main()
    runner.assert_not_called()


def test_local_target_does_not_expose_token_in_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    """Передать токен только через окружение при локальном запуске."""
    monkeypatch.setenv("LKS_SCHEMATHESIS_DISPOSABLE", "synthetic")
    monkeypatch.setenv("LKS_SCHEMATHESIS_TOKEN", "synthetic-token")
    monkeypatch.setenv("LKS_SCHEMATHESIS_URL", "http://127.0.0.1:8000")
    runner = Mock(return_value=0)
    monkeypatch.setattr(run_schemathesis.subprocess, "call", runner)
    assert run_schemathesis.main() == 0
    assert "synthetic-token" not in str(runner.call_args)
