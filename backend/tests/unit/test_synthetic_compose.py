"""Проверки границ отдельной синтетической среды."""

from pathlib import Path

import yaml


def test_synthetic_compose_has_no_external_service_configuration() -> None:
    """Тестовая среда не наследует общие секреты и не запускает доставку."""
    compose_path = Path(__file__).resolve().parents[3] / "docker-compose.t14-test.yml"
    compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    services = compose["services"]

    assert set(services) == {"postgres", "redis", "migrate", "api"}
    assert compose["networks"]["isolated"]["internal"] is True
    for service in services.values():
        assert "env_file" not in service
        assert service["networks"] == ["isolated"]
    assert "ports" not in services["postgres"]
    assert "ports" not in services["redis"]
    assert services["api"]["ports"] == [
        "127.0.0.1:${LKS_TEST_API_PORT:?Укажите свободный локальный порт}:8000"
    ]
    for name in ("api", "migrate"):
        environment = services[name]["environment"]
        assert environment["TANDEM_MODE"] == "snapshot"
        assert environment["TANDEM_DB_DSN"] == ""
        assert environment["TANDEM_BUS_URL"] == ""
