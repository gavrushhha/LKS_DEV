"""Очередь подтверждаемой доставки изменений локальной БД в НСИ."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import JSON, BigInteger, CheckConstraint, DateTime, Identity, Index, Integer, Text, Uuid, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class TandemOutbox(Base):
    """Снимок одной операции. Содержимое сообщения сохраняется до подтверждения НСИ."""

    __tablename__ = "tandem_outbox"
    __table_args__ = (
        CheckConstraint("operation IN ('insert','update','delete')", name="ck_tandem_outbox_operation"),
        Index("ix_tandem_outbox_pending", "id", postgresql_where=text("delivered_at IS NULL")),
        Index("ix_tandem_outbox_record", "source_table", "record_id", "id"),
    )

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer(), "sqlite"), Identity(), primary_key=True
    )
    message_id: Mapped[UUID] = mapped_column(
        Uuid, unique=True, default=uuid4, server_default=text("gen_random_uuid()")
    )
    source_table: Mapped[str] = mapped_column(Text)
    record_id: Mapped[str] = mapped_column(Text)
    operation: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict[str, object]] = mapped_column(JSONB().with_variant(JSON(), "sqlite"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
    )
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
    )
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
