"""Сохранённые расписания формирования отчётов."""

import uuid

from sqlalchemy import JSON, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class ReportSchedule(Base):
    """Параметры будущего запуска и владелец расписания."""

    __tablename__ = "report_schedule"
    __table_args__ = {"schema": "app"}

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    cron_expression: Mapped[str] = mapped_column(String(128), nullable=False)
    request: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)
