"""Базовый класс моделей."""

from sqlalchemy import MetaData
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Все модели ЛКС наследуются от этого класса."""

    metadata = MetaData(schema="education")
