"""Проверка защиты настроек для рабочих окружений."""

import pytest
from pydantic import SecretStr, ValidationError

from app.core.config import Settings


@pytest.mark.parametrize(
    "other",
    [
        {"app_env": "stage"},
        {"app_env": "prod"},
        {"access_stub_policy_file": "global.json"},
        {"identity_jwks_url": "https://identity.example/jwks"},
        {"access_base_url": "https://access.example"},
    ],
)
def test_course_policy_only_in_isolated_dev(other):
    """Запретить совмещение отдельной политики дисциплин с общим входом и рабочими средами."""
    with pytest.raises(ValidationError, match="COURSES_ACCESS_STUB_POLICY_FILE"):
        Settings(courses_access_stub_policy_file="courses.json", _env_file=None, **other)


def test_stage_rejects_local_development_dsn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LKS_DB_DSN", raising=False)
    with pytest.raises(ValidationError):
        Settings(app_env="stage", _env_file=None)


def test_prod_requires_tandem_dsn() -> None:
    with pytest.raises(ValidationError):
        Settings(
            app_env="prod",
            lks_db_dsn=SecretStr("postgresql+asyncpg://user:password@database/lks"),
            tandem_db_dsn=SecretStr(""),
            _env_file=None,
        )


@pytest.mark.parametrize("enabled", [True, False])
def test_workload_enabled_by_default_and_can_be_disabled_in_production(
    enabled: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Подключить нагрузку по умолчанию и сохранить возможность отключения."""
    monkeypatch.delenv("REPORT_WORKLOAD_ENABLED", raising=False)
    if not enabled:
        monkeypatch.setenv("REPORT_WORKLOAD_ENABLED", "false")
    configured = Settings(
        app_env="prod",
        lks_db_dsn=SecretStr("postgresql+asyncpg://user:test@database/lks"),
        tandem_db_dsn=SecretStr("postgresql+asyncpg://readonly:test@source/tandem"),
        identity_jwks_url="https://identity.example/.well-known/jwks.json",
        _env_file=None,
    )
    assert configured.report_workload_enabled is enabled


def test_secret_is_masked() -> None:
    settings = Settings(lks_db_dsn=SecretStr("postgresql+asyncpg://user:password@database/lks"))
    assert "password" not in repr(settings)


@pytest.mark.parametrize("schema", ["education", "public"])
def test_schedule_schema_supports_current_and_legacy_database(schema: str) -> None:
    """Разрешить текущую и ранее развёрнутую схему снимков Т2."""
    configured = Settings(schedule_db_schema=schema, _env_file=None)
    assert configured.schedule_db_schema == schema


def test_schedule_schema_rejects_arbitrary_value() -> None:
    """Отклонить произвольное имя схемы до подключения к БД."""
    with pytest.raises(ValidationError, match="schedule_db_schema"):
        Settings(schedule_db_schema="unknown", _env_file=None)


def test_prod_requires_identity_url() -> None:
    with pytest.raises(ValidationError, match="IDENTITY_JWKS_URL"):
        Settings(
            app_env="prod",
            lks_db_dsn=SecretStr("postgresql+asyncpg://user:password@database/lks"),
            tandem_db_dsn=SecretStr("postgresql+asyncpg://user:password@source/tandem"),
            identity_jwks_url="",
            _env_file=None,
        )


def test_docs_disabled_in_production() -> None:
    import os
    import subprocess
    import sys

    env = os.environ.copy()
    env.update(
        {
            "APP_ENV": "prod",
            "LKS_DB_DSN": "postgresql+asyncpg://user:test@database/lks",
            "TANDEM_DB_DSN": "postgresql+asyncpg://readonly:test@source/tandem",
            "IDENTITY_JWKS_URL": "https://identity.example/.well-known/jwks.json",
        }
    )
    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-c",
            "from app.main import app; assert app.docs_url is None and app.openapi_url is None",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
