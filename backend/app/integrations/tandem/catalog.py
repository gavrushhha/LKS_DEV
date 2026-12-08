"""Типы и поля доступных для записи справочников REST НСИ."""

import math
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path

from pydantic import TypeAdapter

from app.integrations.tandem.client import BusError


@lru_cache(maxsize=1)
def writable_catalog() -> dict[str, dict[str, str]]:
    """Прочитать поставляемый снимок схемы разрешённых типов."""
    try:
        schema = Path(__file__).with_name("writable_catalog.json").read_bytes()
        return TypeAdapter(dict[str, dict[str, str]]).validate_json(schema)
    except (OSError, ValueError) as exc:
        raise BusError("Не удалось загрузить структуру справочников НСИ") from exc


def _matches_type(value: object, kind: str) -> bool:
    if value is None:
        return True
    if kind == "boolean":
        return isinstance(value, bool)
    if kind in ("integer", "long"):
        limit = 2 ** (31 if kind == "integer" else 63)
        return type(value) is int and -limit <= value < limit
    if kind == "double":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        try:
            return math.isfinite(value)
        except OverflowError:
            return False
    if not isinstance(value, str):
        return False
    if kind in ("text", "URL"):
        return True
    if kind.startswith("string ("):
        return len(value) <= int(kind.removeprefix("string (").removesuffix(")"))
    try:
        if kind == "date":
            return date.fromisoformat(value).isoformat() == value
        if kind == "timestamp" and len(value) > 10 and value[10] in ("T", " "):
            datetime.fromisoformat(value)
            return True
    except ValueError:
        return False
    return False


def validate_field(entity: str, attribute: str, value: object) -> None:
    """Остановить доставку, если значение несовместимо со скалярным полем приёмника."""
    kind = writable_catalog().get(entity, {}).get(attribute)
    if kind is None or not _matches_type(value, kind):
        raise BusError("Значение локальной записи несовместимо с типом поля НСИ")
