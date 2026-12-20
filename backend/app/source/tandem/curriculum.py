"""Чтение проверенного представления учебных планов через общий пул Тандема."""

import re
from typing import Protocol
from uuid import UUID

import asyncpg  # type: ignore[import-untyped]
from pydantic import ValidationError

from app.schemas.curriculum import CurriculumSnapshot, CurriculumSourceKind
from app.source.tandem.client import TandemClient

_VIEW = re.compile(r"[a-z_][a-z0-9_]{0,62}\.[a-z_][a-z0-9_]{0,62}")


class CurriculumSourceUnavailable(Exception):
    """Отсутствие доступного или однозначно подтверждённого снимка источника."""


class CurriculumSource(Protocol):
    """Контракт чтения одного учебного плана."""

    @property
    def kind(self) -> CurriculumSourceKind:
        """Получить происхождение из конфигурации адаптера."""
        ...

    async def read_curriculum(self, student_id: UUID, year: int) -> CurriculumSnapshot | None:
        """Получить один подтверждённый снимок или явное отсутствие."""
        ...


class TandemCurriculumSource:
    """Адаптер явно выбранного нормализованного представления."""

    kind: CurriculumSourceKind = "view"

    def __init__(self, client: TandemClient, view: str) -> None:
        """Получить общий пул и проверить имя настроенного представления."""
        if _VIEW.fullmatch(view) is None:
            raise ValueError("Укажите схему и имя представления латиницей в нижнем регистре")
        schema, name = view.split(".")
        # Идентификаторы проверены выше. Значения никогда не подставляются в SQL.
        self._query = f"""
            SELECT CASE WHEN octet_length(snapshot::text) <= 1048576 THEN snapshot::text END AS snapshot
            FROM "{schema}"."{name}"
            WHERE student_id = $1 AND year = $2
            LIMIT 2
        """  # noqa: S608
        self._client = client

    async def read_curriculum(self, student_id: UUID, year: int) -> CurriculumSnapshot | None:
        """Проверить однозначность и идентичность ограниченной выборки источника."""
        try:
            await self._client.connect()
            rows = await self._client.fetch(self._query, student_id, year)
        except (OSError, TimeoutError, ValueError, asyncpg.PostgresError) as exc:
            raise CurriculumSourceUnavailable("Источник учебных планов недоступен") from exc
        if not rows:
            return None
        if len(rows) != 1 or not isinstance(rows[0]["snapshot"], str):
            raise CurriculumSourceUnavailable("Снимок источника неоднозначен или превышает допустимый размер")
        try:
            snapshot = CurriculumSnapshot.model_validate_json(rows[0]["snapshot"])
        except ValidationError as exc:
            raise CurriculumSourceUnavailable("Снимок не соответствует контракту источника") from exc
        if (snapshot.student_id, snapshot.year) != (student_id, year):
            raise CurriculumSourceUnavailable("Снимок источника относится к другому студенту или году")
        return snapshot
