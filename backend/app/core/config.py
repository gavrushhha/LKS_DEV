"""Настройки приложения (pydantic-settings)."""

from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        secrets_dir="/run/secrets" if Path("/run/secrets").is_dir() else None,
        extra="ignore",
    )

    app_env: Literal["dev", "stage", "prod"] = "dev"
    app_name: str = "lks-education"
    report_schedule_enabled: bool = False
    report_workload_enabled: bool = True
    journal_utc_offset_minutes: int = Field(default=180, ge=-14 * 60, le=14 * 60)
    log_level: str = "INFO"
    otel_traces_endpoint: str = ""

    lks_db_dsn: SecretStr = SecretStr("postgresql+asyncpg://lks:lks@localhost:5432/lks")

    # Источник расписания: только чтение (ТЗ, 2.2)
    tandem_mode: Literal["replica", "snapshot"] = "snapshot"
    tandem_schema_version: str | None = None
    tandem_source_utc_offset_minutes: int | None = Field(default=None, ge=-14 * 60, le=14 * 60)
    tandem_db_dsn: SecretStr = SecretStr("")
    tandem_pool_min: int = 1
    tandem_pool_max: int = 10
    tandem_statement_timeout_ms: int = 5000
    tandem_budget_rpm: int = 60
    student_roster_sync_enabled: bool = False
    student_roster_sync_interval_seconds: int = Field(default=300, ge=1)
    student_roster_max_records: int = Field(default=100_000, ge=1)

    # REST-адаптер мастер-системы для исходящих изменений ЛКС.
    tandem_bus_url: str = ""
    tandem_bus_username: str = ""
    tandem_bus_password: SecretStr = Field(default=SecretStr(""), repr=False)
    tandem_bus_source: str = "dev_api"
    tandem_bus_destination: str = "nsi"
    tandem_bus_bindings_file: str | None = None
    tandem_bus_timeout_seconds: float = Field(default=10.0, gt=0, le=60)

    redis_dsn: SecretStr = SecretStr("redis://localhost:6379/0")
    rabbitmq_dsn: SecretStr = SecretStr("amqp://guest:guest@localhost:5672/")
    schedule_cache_ttl_seconds: int = Field(default=60, ge=1, le=60)
    bell_schedule_public_titles: frozenset[str] = frozenset()
    schedule_mock_enabled: bool = False
    schedule_source_timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    schedule_degraded_after_seconds: int = Field(default=30, gt=0)
    kafka_username: str = ""
    kafka_password: SecretStr = Field(default=SecretStr(""), repr=False)
    schedule_db_schema: Literal["education", "public"] = "education"
    schedule_snapshot_ttl_seconds: int = Field(default=48 * 60 * 60, gt=0)
    dictionary_cache_ttl_seconds: int = Field(default=60, ge=1, le=60)
    dictionary_db_schema: Literal["education", "public"] = "education"
    dictionary_source_timeout_seconds: float = Field(default=10.0, gt=0, le=60)

    identity_jwks_url: str = ""
    access_base_url: str = ""
    access_stub_policy_file: str = ""
    courses_access_stub_policy_file: str = ""
    files_base_url: str = ""
    request_edo_enabled: bool = False
    statement_bindings_file: str | None = None
    statement_rating_bindings_file: str | None = None
    statement_pdf_font_path: str = ""
    thesis_s3_bucket: str = ""
    teacher_docs_s3_bucket: str = ""
    sed_provider: Literal["stub", "real"] = "stub"
    teacher_docs_assignees_file: str = ""
    teacher_docs_s3_endpoint_url: str = ""
    teacher_docs_s3_region: str = "us-east-1"
    teacher_docs_s3_access_key: SecretStr = Field(default=SecretStr(""), repr=False)
    teacher_docs_s3_secret_key: SecretStr = Field(default=SecretStr(""), repr=False)
    teacher_docs_max_file_bytes: int = Field(default=20 * 1024 * 1024, ge=1, le=2_147_483_647)
    sick_leave_s3_bucket: str = ""
    sick_leave_s3_endpoint_url: str = ""
    sick_leave_s3_region: str = "us-east-1"
    sick_leave_s3_access_key: SecretStr = Field(default=SecretStr(""), repr=False)
    sick_leave_s3_secret_key: SecretStr = Field(default=SecretStr(""), repr=False)
    sick_leave_max_file_bytes: int = Field(default=10 * 1024 * 1024, ge=1)
    sick_leave_recipient_bindings_file: str = ""
    sick_leave_notification_retry_seconds: int = Field(default=30, ge=1, le=3600)
    thesis_s3_endpoint_url: str = ""
    thesis_s3_region: str = "us-east-1"
    thesis_s3_access_key: SecretStr = Field(default=SecretStr(""), repr=False)
    thesis_s3_secret_key: SecretStr = Field(default=SecretStr(""), repr=False)
    statement_s3_bucket: str = ""
    courses_s3_bucket: str = ""
    courses_s3_endpoint_url: str = ""
    courses_s3_region: str = "us-east-1"
    courses_s3_access_key: SecretStr = Field(default=SecretStr(""), repr=False)
    courses_s3_secret_key: SecretStr = Field(default=SecretStr(""), repr=False)
    courses_max_file_bytes: int = Field(default=20 * 1024 * 1024, ge=1, le=2_147_483_647)
    statement_files_directory: str = ""
    statement_events_exchange: str = "lks.statements.v1"
    statement_s3_endpoint_url: str = ""
    statement_s3_region: str = "us-east-1"
    statement_s3_access_key: SecretStr = Field(default=SecretStr(""), repr=False)
    statement_s3_secret_key: SecretStr = Field(default=SecretStr(""), repr=False)

    allowed_period_days: int = Field(default=92, description="Максимальный период выборки расписания")

    @model_validator(mode="after")
    def validate_environment(self) -> "Settings":
        if self.student_roster_sync_enabled:
            try:
                target = make_url(self.lks_db_dsn.get_secret_value())
                source = make_url(self.tandem_db_dsn.get_secret_value())
            except (ValueError, ArgumentError):
                raise ValueError("Укажите подключения к ЛКС и Тандему") from None
            if (
                not source.database
                or not target.database
                or target.database.lower() in {"unisirius", "nsisirius", source.database.lower()}
                or any(key in target.query for key in ("database", "dbname", "service"))
            ):
                raise ValueError("Для состава групп нужны отдельные базы ЛКС и Тандема")
        if self.otel_traces_endpoint:
            endpoint = urlsplit(self.otel_traces_endpoint)
            if (
                endpoint.scheme not in {"http", "https"}
                or not endpoint.hostname
                or endpoint.username is not None
                or endpoint.password is not None
                or endpoint.query
                or endpoint.fragment
                or (self.app_env != "dev" and endpoint.scheme != "https")
            ):
                raise ValueError("OTEL_TRACES_ENDPOINT должен быть адресом без учётных данных и параметров")
        if self.courses_s3_bucket and not (
            self.courses_s3_access_key.get_secret_value() and self.courses_s3_secret_key.get_secret_value()
        ):
            raise ValueError("Для S3 дисциплин необходимо настроить ключи доступа")
        if self.statement_files_directory and self.app_env != "dev":
            raise ValueError("Локальное хранилище ведомостей разрешено только для dev")
        if self.statement_files_directory and self.statement_s3_bucket:
            raise ValueError("Выберите одно хранилище ведомостей")
        if self.statement_s3_bucket and not (
            self.statement_s3_access_key.get_secret_value()
            and self.statement_s3_secret_key.get_secret_value()
        ):
            raise ValueError("Для S3 ведомостей необходимо настроить ключи доступа")
        if self.access_stub_policy_file and self.app_env != "dev":
            raise ValueError("ACCESS_STUB_POLICY_FILE разрешён только для dev")
        if self.courses_access_stub_policy_file and (
            self.app_env != "dev"
            or self.access_stub_policy_file
            or self.identity_jwks_url
            or self.access_base_url
        ):
            raise ValueError("COURSES_ACCESS_STUB_POLICY_FILE разрешён только в dev без общего провайдера")
        if self.app_env in {"stage", "prod"}:
            dsn = self.lks_db_dsn.get_secret_value()
            if not dsn or "localhost" in dsn or ":lks@" in dsn:
                raise ValueError("Для stage/prod необходимо настроить LKS_DB_DSN")
        if self.app_env == "prod" and not self.tandem_db_dsn.get_secret_value():
            raise ValueError("Для prod необходимо настроить TANDEM_DB_DSN")
        if self.app_env == "prod" and not self.identity_jwks_url.strip():
            raise ValueError("Для prod необходимо настроить IDENTITY_JWKS_URL")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
