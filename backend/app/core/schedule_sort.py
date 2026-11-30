"""Разрешённая сортировка коллекции расписания."""

DEFAULT_SCHEDULE_SORT = "date,pair_number"


def parse_schedule_sort(value: str) -> tuple[tuple[str, bool], ...]:
    """Проверить поля сортировки и направление каждого поля."""
    parts = value.split(",")
    fields = [part.removeprefix("-") for part in parts]
    if not 1 <= len(parts) <= 2 or len(set(fields)) != len(fields):
        raise ValueError("Нужны одно или два разных поля сортировки")
    if any(field not in {"date", "pair_number"} for field in fields):
        raise ValueError("Сортировка разрешена только по date и pair_number")
    ordering = tuple((field, part.startswith("-")) for field, part in zip(fields, parts, strict=True))
    # Одна запись источника может присутствовать в соседних снимках на разных датах.
    # Дата устраняет равенство позиции, когда основная сортировка задана только по паре.
    return ordering if "date" in fields else (*ordering, ("date", False))
