"""Точка входа FastAPI-приложения."""

import asyncio
import re
import traceback
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from time import monotonic
from typing import Any
from uuid import uuid4

import boto3  # type: ignore[import-untyped]
import httpx
import structlog
from botocore.config import Config as S3Config  # type: ignore[import-untyped]
from fastapi import FastAPI, Request
from opentelemetry import trace
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from pydantic import BaseModel
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from sqlalchemy import delete, func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import Response

from app import __version__
from app.api.v1 import metrics, system
from app.api.v1.router import api_router
from app.core.config import settings
from app.core.dictionary_cache import RedisDictionaryCache, dictionary_cache_prefix
from app.core.documentation import install_stage_documentation
from app.core.errors import problem_response, register_exception_handlers
from app.core.http_metrics import observe_http
from app.core.lks_db import create_lks_engine
from app.core.logging import configure_logging, get_logger
from app.core.outbox_monitor import monitor_outboxes
from app.core.report_deps import build_workload_adapter, get_report_data_service
from app.core.schedule_cache import ScheduleCache
from app.core.schedule_snapshot_store import RedisScheduleSnapshotStore
from app.core.schedule_source_status_store import RedisScheduleSourceStatusStore
from app.core.tracing import create_tracing_provider
from app.integrations.access import AccessClient
from app.integrations.access_stub import StubAccessProvider
from app.integrations.course_files import CourseFiles
from app.integrations.http import ExternalHttpClient
from app.integrations.identity import IdentityClient, IdentityProvider
from app.integrations.statement_contracts import (
    UnconfiguredStatementFiles,
)
from app.integrations.statement_files import LocalStatementFiles, S3StatementFiles
from app.models.journal import AttendanceBulkRequestRecord, BulkRequestRecord
from app.models.statement_support import StatementImportRequest
from app.repositories.dictionary_repository import DictionaryRepository
from app.repositories.journal_summary import JournalSummaryRepository
from app.repositories.lks_dictionaries import LksDictionarySource
from app.repositories.report_jobs import ReportJobRepository
from app.repositories.schedule_repository import ScheduleRepository
from app.services.bell_schedule_service import BellScheduleService, LksBellScheduleSource
from app.services.brs_calculation import TandemSummaryCalculation
from app.services.dictionary_service import DictionaryService
from app.services.journal_read_access import JournalReadAccess
from app.services.journal_summary import JournalSummaryService
from app.services.lks_schedule_source import LksScheduleSource
from app.services.report_jobs import ReportJobWorker
from app.services.schedule_circuit_breaker import ScheduleCircuitBreaker
from app.services.schedule_service import ScheduleService
from app.services.statement_policy import StatementWorkflowPolicy
from app.services.statement_rating import TandemStatementRating
from app.services.student_roster import maintain_student_roster
from app.source.mock.schedule import MockScheduleSource
from app.source.tandem.client import TandemClient
from app.source.tandem.statement_reader import TandemStatementSource

configure_logging(settings.log_level)
logger = get_logger(__name__)


class HealthResponse(BaseModel):
    status: str
    version: str


class LKSApp(FastAPI):
    def openapi(self) -> dict[str, Any]:
        schema = super().openapi()
        # Успешный ответ /ready возвращается как JSONResponse, несмотря на класс ошибки маршрута.
        schema["paths"]["/ready"]["get"]["responses"]["200"]["content"].pop("application/problem+json", None)
        # Заменяем только автоматически сгенерированный 422 валидации FastAPI.
        for path_item in schema.get("paths", {}).values():
            if not isinstance(path_item, dict):
                continue
            for method, operation in path_item.items():
                if method not in {"get", "put", "post", "delete", "options", "head", "patch", "trace"}:
                    continue
                responses = operation.get("responses")
                if not isinstance(responses, dict) or "422" not in responses:
                    continue
                validation = responses["422"].get("content", {}).get("application/json", {}).get("schema", {})
                if validation.get("$ref") != "#/components/schemas/HTTPValidationError":
                    continue
                responses.pop("422", None)
                if "400" not in responses:
                    responses["400"] = {
                        "description": "Некорректные параметры запроса",
                        "content": {
                            "application/problem+json": {"schema": {"$ref": "#/components/schemas/Problem"}}
                        },
                    }
        return schema


async def purge_expired_bulk_results(sessions: async_sessionmaker[AsyncSession]) -> None:
    async with sessions.begin() as session:
        for model in (BulkRequestRecord, AttendanceBulkRequestRecord, StatementImportRequest):
            await session.execute(delete(model).where(model.expires_at <= func.now()))


async def _maintain_bulk_results(sessions: async_sessionmaker[AsyncSession]) -> None:
    while True:
        try:
            await purge_expired_bulk_results(sessions)
        except (SQLAlchemyError, OSError):
            logger.warning("bulk_result_cleanup_failed", exc_info=True)
        await asyncio.sleep(60)


async def _run_report_jobs(app: FastAPI) -> None:
    """Обрабатывать очередь с отдельными сессиями и dev-идентификацией."""
    while True:
        try:
            async with app.state.db_sessions() as queue_session, app.state.db_sessions() as data_session:
                identity = StubAccessProvider.from_file(settings.access_stub_policy_file, environment="dev")
                # Для фонового задания права и личность должны происходить из одной актуальной политики.
                report_access = AccessClient(identity)
                summary = JournalSummaryService(
                    JournalSummaryRepository(data_session),
                    JournalReadAccess(data_session, report_access),
                    TandemSummaryCalculation(),
                )
                worker = ReportJobWorker(
                    ReportJobRepository(queue_session),
                    identity,
                    get_report_data_service(
                        summary, build_workload_adapter(app, data_session, report_access)
                    ),
                    app.state.statement_files,
                )
                handled = await worker.run_once()
            if not handled:
                await asyncio.sleep(2)
        except (SQLAlchemyError, OSError, ValueError) as exc:
            logger.warning("report_worker_unavailable", error_type=type(exc).__name__)
            await asyncio.sleep(5)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Открыть общие ресурсы приложения и освободить их при остановке."""
    logger.info("app_started", env=settings.app_env, tandem_mode=settings.tandem_mode)
    app.state.tracing_provider = create_tracing_provider(settings.otel_traces_endpoint)
    stub = (
        StubAccessProvider.from_file(settings.access_stub_policy_file, environment=settings.app_env)
        if settings.access_stub_policy_file
        else None
    )
    app.state.access_stub = stub
    app.state.external_http = httpx.AsyncClient()
    app.state.external_transport = ExternalHttpClient(app.state.external_http)
    app.state.identity_client = IdentityClient(app.state.external_transport)
    app.state.rabbitmq = None
    app.state.rabbitmq_lock = asyncio.Lock()
    app.state.db = create_lks_engine(settings.lks_db_dsn.get_secret_value())
    app.state.db_sessions = async_sessionmaker(app.state.db, expire_on_commit=False)
    # Старые снимки Т2 развёрнуты в public; настройка действует только на чтение расписания.
    app.state.schedule_db_sessions = async_sessionmaker(
        app.state.db.execution_options(schema_translate_map={"education": settings.schedule_db_schema}),
        expire_on_commit=False,
    )
    dictionary_sessions = async_sessionmaker(
        app.state.db.execution_options(
            schema_translate_map={"education": settings.dictionary_db_schema},
            isolation_level="REPEATABLE READ",
            postgresql_readonly=True,
        ),
        expire_on_commit=False,
    )
    app.state.dictionary_sessions = dictionary_sessions
    app.state.redis = Redis.from_url(
        settings.redis_dsn.get_secret_value(),
        decode_responses=True,
        socket_connect_timeout=0.5,
        socket_timeout=0.5,
        retry=Retry(NoBackoff(), 0),
    )
    app.state.access_client = AccessClient(
        stub,
        app.state.redis,
        namespace=f"{settings.app_env}:stub:{stub.namespace}" if stub else "unconfigured",
    )
    app.state.dictionary_service = DictionaryService(
        DictionaryRepository(
            LksDictionarySource(
                dictionary_sessions,
                timeout_seconds=settings.dictionary_source_timeout_seconds,
            )
        ),
        RedisDictionaryCache(app.state.redis),
        settings.dictionary_cache_ttl_seconds,
        cache_prefix=dictionary_cache_prefix(
            settings.lks_db_dsn.get_secret_value(), settings.dictionary_db_schema
        ),
        source_system="tandem",
    )
    # Клиент Тандема создаётся сразу, но пул подключается лениво при первом обращении.
    app.state.schedule_snapshots = RedisScheduleSnapshotStore(app.state.redis)
    # Статус синхронизации отделён от старых меток HTTP-чтения ЛКС.
    app.state.schedule_source_status = RedisScheduleSourceStatusStore(
        app.state.redis, key=f"schedule:sync-source-status:v1:{settings.tandem_mode}"
    )
    # Этот breaker защищает чтение ЛКС. Метки чтения Тандема должны поступать из синхронизации Т2.
    app.state.schedule_breaker = ScheduleCircuitBreaker()
    app.state.schedule_status_repository = ScheduleRepository(app.state.schedule_db_sessions)
    app.state.tandem_client = TandemClient()
    app.state.statement_source = TandemStatementSource(
        app.state.tandem_client, settings.statement_bindings_file
    )
    app.state.statement_policy = StatementWorkflowPolicy(app.state.access_client)
    app.state.statement_rating = TandemStatementRating(settings.statement_rating_bindings_file)
    app.state.course_files = None
    course_client = None
    if settings.courses_s3_bucket:
        course_client = boto3.client(
            "s3",
            endpoint_url=settings.courses_s3_endpoint_url or None,
            region_name=settings.courses_s3_region,
            aws_access_key_id=settings.courses_s3_access_key.get_secret_value(),
            aws_secret_access_key=settings.courses_s3_secret_key.get_secret_value(),
            config=S3Config(connect_timeout=2, read_timeout=5, retries={"max_attempts": 1}),
        )
        app.state.course_files = CourseFiles(course_client, settings.courses_s3_bucket)
    app.state.statement_s3_client = None
    if settings.statement_s3_bucket:
        app.state.statement_s3_client = boto3.client(
            "s3",
            endpoint_url=settings.statement_s3_endpoint_url or None,
            region_name=settings.statement_s3_region,
            aws_access_key_id=settings.statement_s3_access_key.get_secret_value(),
            aws_secret_access_key=settings.statement_s3_secret_key.get_secret_value(),
            config=S3Config(connect_timeout=2, read_timeout=5, retries={"max_attempts": 1}),
        )
        app.state.statement_files = S3StatementFiles(
            app.state.statement_s3_client, settings.statement_s3_bucket
        )
    elif settings.statement_files_directory:
        app.state.statement_files = LocalStatementFiles(Path(settings.statement_files_directory))
    else:
        app.state.statement_files = UnconfiguredStatementFiles()
    app.state.report_worker_available = bool(
        settings.app_env == "dev"
        and stub
        and (settings.statement_files_directory or settings.statement_s3_bucket)
    )
    report_worker = asyncio.create_task(_run_report_jobs(app)) if app.state.report_worker_available else None
    app.state.schedule_service = None
    app.state.bell_schedule_service = None
    if settings.app_env == "dev" and settings.schedule_mock_enabled:
        app.state.bell_schedule_service = BellScheduleService(
            MockScheduleSource(), app.state.redis, scope="dev:mock"
        )
        app.state.schedule_service = ScheduleService(
            MockScheduleSource(), ScheduleCache(app.state.redis), settings.schedule_cache_ttl_seconds
        )
    elif not settings.schedule_mock_enabled and settings.tandem_mode == "snapshot":
        app.state.bell_schedule_service = BellScheduleService(
            LksBellScheduleSource(app.state.db_sessions),
            app.state.redis,
        )
        app.state.schedule_service = ScheduleService(
            LksScheduleSource(
                ScheduleRepository(app.state.schedule_db_sessions, room_sessions=dictionary_sessions)
            ),
            ScheduleCache(app.state.redis),
            settings.schedule_cache_ttl_seconds,
            access_scope="lks:snapshot:all:v1",
        )
    cleanup = asyncio.create_task(_maintain_bulk_results(app.state.db_sessions))
    roster_worker = (
        asyncio.create_task(maintain_student_roster(app.state.db_sessions, app.state.tandem_client))
        if settings.student_roster_sync_enabled
        else None
    )
    outbox_monitor = asyncio.create_task(
        monitor_outboxes(
            app.state.db_sessions, app.state.schedule_source_status, app.state.schedule_status_repository
        )
    )
    try:
        yield
    finally:
        if roster_worker is not None:
            roster_worker.cancel()
            with suppress(asyncio.CancelledError):
                await roster_worker
        if report_worker is not None:
            report_worker.cancel()
            with suppress(asyncio.CancelledError):
                await report_worker
        cleanup.cancel()
        outbox_monitor.cancel()
        with suppress(asyncio.CancelledError):
            await cleanup
        with suppress(asyncio.CancelledError):
            await outbox_monitor
        if app.state.rabbitmq is not None:
            await app.state.rabbitmq.close()
        if app.state.statement_s3_client is not None:
            await asyncio.to_thread(app.state.statement_s3_client.close)
        if course_client is not None:
            await asyncio.to_thread(course_client.close)
        await app.state.external_http.aclose()
        await app.state.redis.aclose()
        await app.state.db.dispose()
        await app.state.tandem_client.close()
        if app.state.tracing_provider is not None:
            await asyncio.to_thread(app.state.tracing_provider.shutdown)
        logger.info("app_stopped")


async def _request_id_middleware(request: Request, call_next: RequestResponseEndpoint) -> Response:
    """Связать ответ и безопасные логи с проверенным идентификатором запроса."""
    incoming = request.headers.get("X-Request-ID", "")
    request_id = incoming if re.fullmatch(r"[A-Za-z0-9._-]{1,128}", incoming) else str(uuid4())
    request.state.trace_id = request_id
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(trace_id=request_id)
    span_context = trace.get_current_span().get_span_context()
    if span_context.is_valid:
        structlog.contextvars.bind_contextvars(otel_trace_id=f"{span_context.trace_id:032x}")
    started = monotonic()
    try:
        try:
            response = await call_next(request)
        except SQLAlchemyError as exc:
            # DETAIL драйвера может содержать ПДн: сохраняем только расположение кадров стека.
            logger.error(
                "unhandled_database_error",
                error_type=type(exc).__name__,
                frames=[
                    {"file": Path(frame.filename).name, "line": frame.lineno, "function": frame.name}
                    for frame in traceback.extract_tb(exc.__traceback__)
                ],
            )
            response = problem_response(
                500, "internal_error", "Внутренняя ошибка сервера", trace_id=request_id
            )
        except Exception:
            logger.exception("unhandled_exception")
            response = problem_response(
                500, "internal_error", "Внутренняя ошибка сервера", trace_id=request_id
            )
        response.headers["X-Request-ID"] = request_id
        if request.url.path == "/api/v1/teacher-docs" or request.url.path.startswith("/api/v1/teacher-docs/"):
            response.headers["Cache-Control"] = "private, no-store"
        route = request.scope.get("route")
        path = getattr(route, "path", "")
        # Новые версии FastAPI могут возвращать исходный маршрут без префикса включающего router.
        if (
            path.startswith("/")
            and not path.startswith("/api/v1/")
            and request.url.path.startswith("/api/v1/")
        ):
            path = "/api/v1" + path
        observe_http(
            path,
            request.method,
            response.status_code,
            monotonic() - started,
            getattr(request.state, "schedule_cache_status", "unknown"),
        )
        if path.endswith("/summary") or path.startswith(("/api/v1/statements", "/api/v1/gradebook")):
            logger.info(
                "observability_http_request",
                route=path,
                method=request.method,
                status_code=response.status_code,
                duration_seconds=max(0.0, monotonic() - started),
            )
        return response
    finally:
        structlog.contextvars.clear_contextvars()


async def request_id_middleware(request: Request, call_next: RequestResponseEndpoint) -> Response:
    """Связать запрос с входящей трассой, не записывая его содержимое."""
    provider = getattr(request.app.state, "tracing_provider", None)
    if provider is None:
        return await _request_id_middleware(request, call_next)
    carrier = {"traceparent": request.headers.get("traceparent", "")}
    parent = TraceContextTextMapPropagator().extract(carrier)
    tracer = provider.get_tracer("lks.http")
    with tracer.start_as_current_span(
        "http.request",
        context=parent,
        kind=trace.SpanKind.SERVER,
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        response = await _request_id_middleware(request, call_next)
        span.set_attribute("http.response.status_code", response.status_code)
        return response


async def health() -> dict[str, str]:
    """Получить публичный статус живости процесса."""
    return {"status": "ok", "version": __version__}


def create_application(identity_provider: IdentityProvider | None = None) -> LKSApp:
    """Собрать приложение с доступом к документации по настроенной среде."""
    application = LKSApp(
        title="ЛКС — Расписание и Журнал",
        version=__version__,
        description=(
            "Витрина расписания над БД «Тандем.Университет» (только чтение) и журнал успеваемости ЛКС."
        ),
        lifespan=lifespan,
        docs_url="/docs" if settings.app_env == "dev" else None,
        redoc_url="/redoc" if settings.app_env == "dev" else None,
        openapi_url="/openapi.json" if settings.app_env == "dev" else None,
    )
    if settings.app_env == "stage":
        install_stage_documentation(application)
    application.state.identity_provider = identity_provider
    application.middleware("http")(request_id_middleware)
    register_exception_handlers(application)
    application.include_router(api_router, prefix="/api/v1")
    application.add_api_route(
        "/health",
        health,
        methods=["GET"],
        tags=["System"],
        summary="Живость процесса",
        response_model=HealthResponse,
    )
    application.include_router(system.router)
    application.include_router(metrics.router)
    return application


app = create_application()
