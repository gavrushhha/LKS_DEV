"""ORM-модель шкалы оценивания ЛКС."""

import uuid

from sqlalchemy import JSON, Text, Uuid
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class GradingScale(Base):
    """Шкала оценивания с необязательными проходной оценкой и порогами БРС."""

    __tablename__ = "grading_scale"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    values: Mapped[list[str]] = mapped_column(ARRAY(Text).with_variant(JSON, "sqlite"), nullable=False)
    pass_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    brs_thresholds: Mapped[list[dict[str, object]] | None] = mapped_column(
        JSONB().with_variant(JSON(), "sqlite"), nullable=True
    )
