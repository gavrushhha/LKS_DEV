"""Документы преподавателя, последовательные шаги и задачи согласования."""

import uuid

from sqlalchemy import (
    JSON,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class DocItem(Base):
    """Документ преподавателя с собственным состоянием и архивным признаком."""

    __tablename__ = "doc_item"
    __table_args__ = (
        CheckConstraint("length(trim(type)) > 0", name="ck_doc_item_type"),
        CheckConstraint("length(trim(title)) > 0", name="ck_doc_item_title"),
        CheckConstraint(
            "status IN ('draft', 'in_review', 'approved', 'rejected', 'archived')", name="ck_doc_item_status"
        ),
        Index("ix_doc_item_owner_status", "owner_teacher_id", "status"),
        {"schema": "app"},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    type: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(String(16), default="draft", server_default="draft")
    owner_teacher_id: Mapped[uuid.UUID] = mapped_column(Uuid)


class DocRouteStep(Base):
    """Шаг маршрута документа с единственным видом назначения согласующего."""

    __tablename__ = "doc_route_step"
    __table_args__ = (
        CheckConstraint('"order" > 0', name="ck_doc_route_step_order"),
        CheckConstraint(
            "(assignee_role IS NOT NULL AND assignee_user_id IS NULL) OR "
            "(assignee_role IS NULL AND assignee_user_id IS NOT NULL)",
            name="ck_doc_route_step_assignee",
        ),
        CheckConstraint(
            "assignee_role IS NULL OR length(trim(assignee_role)) > 0", name="ck_doc_route_step_role"
        ),
        UniqueConstraint("doc_id", "order", name="uq_doc_route_step_order"),
        UniqueConstraint("id", "doc_id", name="uq_doc_route_step_document"),
        {"schema": "app"},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    doc_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("app.doc_item.id"))
    order: Mapped[int] = mapped_column()
    assignee_role: Mapped[str | None] = mapped_column(String(64))
    assignee_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    resolved_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class DocApprovalTask(Base):
    """Задача конкретного согласующего на шаге маршрута документа."""

    __tablename__ = "doc_approval_task"
    __table_args__ = (
        ForeignKeyConstraint(
            ["step_id", "doc_id"],
            ["app.doc_route_step.id", "app.doc_route_step.doc_id"],
            name="fk_doc_approval_task_step_document",
        ),
        CheckConstraint("status IN ('pending', 'approved', 'rejected')", name="ck_doc_approval_task_status"),
        UniqueConstraint("step_id", name="uq_doc_approval_task_step"),
        Index("ix_doc_approval_task_assignee_status", "assignee_user_id", "status"),
        Index("ix_doc_approval_task_document", "doc_id"),
        {"schema": "app"},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    doc_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    step_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    assignee_user_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    decision_result: Mapped[dict[str, object] | None] = mapped_column(JSON)


class DocAttachment(Base):
    """Вложение документа с параметрами загрузки и признаком подтверждённой копии."""

    __tablename__ = "doc_attachment"
    __table_args__ = (
        CheckConstraint("size_bytes > 0", name="ck_doc_attachment_size"),
        CheckConstraint("length(trim(filename)) > 0", name="ck_doc_attachment_filename"),
        Index("ix_doc_attachment_document", "doc_id"),
        {"schema": "app"},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    doc_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("app.doc_item.id"))
    filename: Mapped[str] = mapped_column(String(255))
    media_type: Mapped[str] = mapped_column(String(127))
    size_bytes: Mapped[int] = mapped_column()
    ready: Mapped[bool] = mapped_column(default=False, server_default="false")


class DocSedRegistration(Base):
    """Сохранённая регистрация документа и состояние локального провайдера СЭД."""

    __tablename__ = "doc_sed_registration"
    __table_args__ = (
        CheckConstraint("provider IN ('stub', 'real')", name="ck_doc_sed_provider"),
        CheckConstraint("status IN ('registered', 'completed', 'rejected')", name="ck_doc_sed_status"),
        CheckConstraint("length(trim(external_id)) > 0", name="ck_doc_sed_external_id"),
        UniqueConstraint("provider", "external_id", name="uq_doc_sed_external_id"),
        {"schema": "app"},
    )

    doc_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("app.doc_item.id"), primary_key=True)
    provider: Mapped[str] = mapped_column(String(16), primary_key=True)
    external_id: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(16))
    payload: Mapped[dict[str, object]] = mapped_column(JSON)
