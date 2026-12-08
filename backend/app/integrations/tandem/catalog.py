"""Типы и поля доступных для записи справочников REST НСИ."""

import math
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path

from pydantic import TypeAdapter

from app.integrations.tandem import BusError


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


_NUMERIC_FLAGS = {"boolean", "integer", "long", "double"}


def encode_fields(entity: str, fields: dict[str, object]) -> dict[str, object]:
    """Представить числа и логические поля строками для REST-адаптера НСИ."""
    result = fields.copy()
    types = writable_catalog().get(entity, {})
    for key, value in fields.items():
        kind = types.get(key)
        if kind not in _NUMERIC_FLAGS:
            continue
        validate_field(entity, key, value)
        if value is None:
            result[key] = ""
        elif kind == "boolean":
            result[key] = "1" if value else "0"
        else:
            result[key] = str(value)
    return result


def decode_fields(entity: str, fields: dict[str, object]) -> dict[str, object]:
    """Вернуть типы доменной модели для сверки текущей записи и повторной доставки."""
    result = fields.copy()
    types = writable_catalog().get(entity, {})
    for key, wire in fields.items():
        kind = types.get(key)
        if kind not in _NUMERIC_FLAGS:
            continue
        value: object = wire
        if isinstance(wire, str):
            try:
                if wire == "":
                    value = None
                elif kind == "boolean":
                    value = {"0": False, "1": True, "false": False, "true": True}[wire.lower()]
                elif kind == "double":
                    number = float(wire)
                    # Полное обновление возвращает и чужие поля: потеря точности недопустима.
                    if Decimal(str(number)) != Decimal(wire):
                        raise ValueError
                    value = number
                else:
                    value = int(wire)
            except (ValueError, KeyError, InvalidOperation):
                raise BusError("Некорректное числовое или логическое поле ответа НСИ") from None
        validate_field(entity, key, value)
        result[key] = value
    return result
