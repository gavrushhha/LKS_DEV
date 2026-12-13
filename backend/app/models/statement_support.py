"""Хранение событий, архива и файлов электронной ведомости."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import JSON, DateTime, Integer, String, Uuid
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class StatementEvent(Base):
    """Transactional outbox с устойчивым идентификатором CloudEvents."""

    __tablename__ = "statement_event"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    statement_id: Mapped[UUID] = mapped_column(Uuid, index=True)
    event_type: Mapped[str] = mapped_column(String(64))
    envelope: Mapped[dict[str, object]] = mapped_column(JSONB().with_variant(JSON(), "sqlite"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class StatementImportRequest(Base):
    """Результат подготовки ведомости по ключу пользователя с суточным сроком хранения."""

    __tablename__ = "statement_import_request"

    key: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    actor_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    result: Mapped[dict[str, object] | None] = mapped_column(JSONB().with_variant(JSON(), "sqlite"))


class StatementRevision(Base):
    """Неизменяемый снимок локальной редакции мастер-ведомости."""

    __tablename__ = "statement_revision"
    __table_args__ = {"schema": "education"}
    statement_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    snapshot: Mapped[dict[str, object]] = mapped_column(JSONB().with_variant(JSON(), "sqlite"))
    actor_id: Mapped[UUID] = mapped_column(Uuid)
    reason: Mapped[str | None] = mapped_column(String(1000))
    action: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class StatementPeriod(Base):
    """Поколение учебного периода после подтверждённого открытия руководителем УО."""

    __tablename__ = "statement_period"
    offering_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    period_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    reopened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    reopened_by: Mapped[UUID] = mapped_column(Uuid)
    reason: Mapped[str] = mapped_column(String(1000))


class StatementFile(Base):
    """Неизменяемый файл редакции и ограниченная по времени ссылка files ЛКС."""

    __tablename__ = "statement_file"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    statement_id: Mapped[UUID] = mapped_column(Uuid, index=True)
    workflow_revision: Mapped[int] = mapped_column(Integer)
    object_key: Mapped[str] = mapped_column(String(500))
    media_type: Mapped[str] = mapped_column(String(128))
    size_bytes: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    template_id: Mapped[str] = mapped_column(String(128))
    token_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
