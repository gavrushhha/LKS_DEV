"""Тестовые записи дисциплин формата Т2; не используются в рабочем DI."""

from dataclasses import dataclass


@dataclass(frozen=True)
class DisciplineRecord:
    """Исходные поля дисциплины для тестов SQL-поиска."""

    id: str
    name: str
    code: str | None


MOCK_DISCIPLINES: tuple[DisciplineRecord, ...] = (
    DisciplineRecord(
        id="2",
        name="Математика",
        code="IT-01",
    ),
    DisciplineRecord(
        id="3",
        name="Основы IT",
        code="CS-02",
    ),
    DisciplineRecord(
        id="1",
        name="История",
        code=None,
    ),
)
