"""Привязки дисциплин и неизменяемые редакции учебных документов."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, String, UniqueConstraint, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class DisciplineOffering(Base):
    """Дополнительные данные закрепления с первичным ключом журнала."""

    __tablename__ = "discipline_offering"
    __table_args__ = {"schema": "app"}

    offering_id: Mapped[UUID] = mapped_column(ForeignKey("education.offering.id"), primary_key=True)
    registry_id: Mapped[UUID]
    part_id: Mapped[UUID]
    title: Mapped[str] = mapped_column(String(500))
    active: Mapped[bool]
    binding_revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))


class CourseVersion:
    """Общие поля редакции файла в закрытом хранилище."""

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    offering_id: Mapped[UUID] = mapped_column(ForeignKey("education.offering.id"))
    version: Mapped[int]
    size: Mapped[int]
    sha256: Mapped[str] = mapped_column(String(64))
    created_by: Mapped[UUID]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RpdVersion(CourseVersion, Base):
    """Версия рабочей программы дисциплины."""

    __tablename__ = "rpd_version"
    __table_args__ = (
        UniqueConstraint("offering_id", "version", name="uq_rpd_version"),
        CheckConstraint("version > 0 AND size > 0", name="ck_rpd_version"),
        {"schema": "app"},
    )


class FosVersion(CourseVersion, Base):
    """Версия фонда оценочных средств."""

    __tablename__ = "fos_version"
    __table_args__ = (
        UniqueConstraint("offering_id", "version", name="uq_fos_version"),
        CheckConstraint("version > 0 AND size > 0", name="ck_fos_version"),
        {"schema": "app"},
    )
