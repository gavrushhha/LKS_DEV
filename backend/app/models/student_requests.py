"""Шаблоны, заявки студентов и метаданные их файлов."""

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    MetaData,
    String,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

JSON_DOCUMENT = JSON().with_variant(JSONB(), "postgresql")


class RequestBase(DeclarativeBase):
    """Метаданные модуля в отдельной схеме базы ЛКС."""

    metadata = MetaData(schema="app")


class RequestTemplate(RequestBase):
    """Версия доступного шаблона с описанием полей."""

    __tablename__ = "request_template"
    __table_args__ = (UniqueConstraint("code", "version"), CheckConstraint("version > 0"), {"schema": "app"})

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    code: Mapped[str] = mapped_column(String(100), nullable=False)
    version: Mapped[int] = mapped_column(nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    kind: Mapped[str] = mapped_column(String(50), nullable=False)
    fields: Mapped[dict[str, Any]] = mapped_column(JSON_DOCUMENT, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class StudentRequest(RequestBase):
    """Заявка с неизменяемым снимком использованного шаблона."""

    __tablename__ = "student_request"
    __table_args__ = (
        CheckConstraint("status IN ('draft', 'accepted', 'in_progress', 'ready', 'issued')"),
        {"schema": "app"},
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    template_id: Mapped[UUID] = mapped_column(ForeignKey("app.request_template.id"), nullable=False)
    student_id: Mapped[UUID] = mapped_column(Uuid, nullable=False, index=True)
    scope_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="draft")
    template_snapshot: Mapped[dict[str, Any]] = mapped_column(JSON_DOCUMENT, nullable=False)
    answers: Mapped[dict[str, Any]] = mapped_column(JSON_DOCUMENT, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class RequestAttachment(RequestBase):
    """Метаданные закрытого объекта, принадлежащего заявке."""

    __tablename__ = "request_attachment"
    __table_args__ = (CheckConstraint("size >= 0"), {"schema": "app"})

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    request_id: Mapped[UUID] = mapped_column(ForeignKey("app.student_request.id"), nullable=False, index=True)
    object_key: Mapped[str] = mapped_column(String(512), nullable=False, unique=True)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    media_type: Mapped[str] = mapped_column(String(255), nullable=False)
    size: Mapped[int] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
