"""Настройки запуска синхронизации состава групп."""

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from app.core.config import Settings


def test_api_environment(monkeypatch):
    """Проверить передачу параметров в API и обязательность выбора для академического отпуска."""
    root = Path(__file__).resolve().parents[3]
    compose = yaml.safe_load((root / "docker-compose.yml").read_text(encoding="utf-8"))
    api = compose["services"]["api"]
    assert {"path": ".env", "required": False} in api["env_file"]
    for key, default in (
        ("STUDENT_ROSTER_SYNC_ENABLED", "false"),
        ("STUDENT_ROSTER_SYNC_INTERVAL_SECONDS", "300"),
        ("STUDENT_ROSTER_ACADEMIC_LEAVE", ""),
    ):
        assert api["environment"][key] == "${" + key + ":-" + default + "}"
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LKS_DB_DSN", "postgresql+asyncpg://localhost/target")
    monkeypatch.setenv("TANDEM_DB_DSN", "postgresql+asyncpg://localhost/source")
    config = Settings(_env_file=None)
    assert not config.student_roster_sync_enabled and config.student_roster_sync_interval_seconds == 300
    monkeypatch.setenv("STUDENT_ROSTER_SYNC_ENABLED", "true")
    monkeypatch.setenv("STUDENT_ROSTER_SYNC_INTERVAL_SECONDS", "120")
    with pytest.raises(ValidationError, match="STUDENT_ROSTER_ACADEMIC_LEAVE"):
        Settings(_env_file=None)
    monkeypatch.setenv("STUDENT_ROSTER_ACADEMIC_LEAVE", "include")
    config = Settings(_env_file=None)
    assert config.student_roster_sync_enabled and config.student_roster_sync_interval_seconds == 120
    assert config.student_roster_academic_leave == "include"


@pytest.mark.parametrize("target", ["source", "unisirius", "nsisirius", "lks?database=unisirius"])
def test_roster_rejects_source_target(target):
    """Запретить назначать источник базой для записи."""
    with pytest.raises(ValidationError, match="отдельные базы"):
        Settings(
            _env_file=None,
            student_roster_sync_enabled=True,
            student_roster_academic_leave="exclude",
            lks_db_dsn=f"postgresql+asyncpg://localhost/{target}",
            tandem_db_dsn="postgresql+asyncpg://localhost/source",
        )
