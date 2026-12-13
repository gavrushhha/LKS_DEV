"""Однозначное чтение конфигурационных JSON-карт без потери повторных ключей."""

import json
from typing import Any


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Повторяющийся ключ карты")
        result[key] = value
    return result


def _nonfinite(value: str) -> None:
    raise ValueError("Неконечное число в карте")


def load_unique_json(value: str) -> Any:
    """Отклонить дубли на любом уровне и нестандартные неконечные JSON-числа."""
    return json.loads(value, object_pairs_hook=_unique_keys, parse_constant=_nonfinite)
