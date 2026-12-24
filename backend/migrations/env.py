"""Окружение Alembic (БД ЛКС)."""

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import async_engine_from_config

from app.core.config import settings
from app.models import (  # noqa: F401
    courses,
    curriculum,
    gradebook,
    grading_management,
    grading_rules,
    grading_scale,
    journal,
    outbox,
    report_job,
    report_schedule,
    schedule_dictionary,
    schedule_snapshot,
    sick_leave,
    statement_support,
    student_requests,
    tandem_outbox,
    teacher_docs,
    thesis,
    workload,
)
from app.models.base import Base

config = context.config
config.set_main_option("sqlalchemy.url", settings.lks_db_dsn.get_secret_value().replace("%", "%%"))

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = [Base.metadata, student_requests.RequestBase.metadata]


def run_migrations_offline() -> None:
    context.configure(
        url=settings.lks_db_dsn.get_secret_value(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def include_name(name, type_, parent_names):  # type: ignore[no-untyped-def]
    """Сравнивать схему ЛКС и только принадлежащие ей таблицы в app."""
    if type_ == "schema":
        return name in {Base.metadata.schema, "app"}
    if type_ == "table" and parent_names.get("schema_name") == "app":
        return name in {
            "discipline_offering",
            "student_roster_link",
            "rpd_version",
            "fos_version",
            "individual_plan",
            "plan_item",
            "elective_choice",
            "trajectory_assignment",
            "trajectory_transition",
            "topic_progress",
            "thesis_work",
            "thesis_version",
            "thesis_review",
            "sick_leave",
            "sick_leave_lesson",
            "sick_leave_upload",
            "sick_leave_notification_batch",
            "sick_leave_notification",
            "report_job",
            "report_schedule",
            "workload_plan",
            "workload_snapshot",
            "workload_fact",
            "request_template",
            "student_request",
            "request_attachment",
            "doc_item",
            "doc_attachment",
            "doc_route_step",
            "doc_approval_task",
            "doc_sed_registration",
        }
    return True


def do_run_migrations(connection) -> None:  # type: ignore[no-untyped-def]
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        include_schemas=True,
        include_name=include_name,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
