"""Формат записи справочника."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field, StrictFloat, StrictInt, StrictStr, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

DictionaryKind = Literal["groups", "teachers", "rooms"]
DICTIONARY_ID_PATTERN = (
    r"^(?:[1-9][0-9]{0,18}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$"
)


class DictionaryItem(BaseModel):
    """Запись с исходным строковым ID; UUID сохранён для совместимости старых заглушек."""

    id: StrictStr = Field(pattern=DICTIONARY_ID_PATTERN)
    # Старый кэш может содержать null, но HTTP-ответ опускает это поле.
    code: StrictStr | SkipJsonSchema[None] = Field(
        default_factory=lambda: None,
        description=(
            "Код источника; для дисциплин — user_code или number при пустом user_code. "
            "Без значения поле опускается."
        ),
    )
    name: StrictStr = Field(min_length=1)
    source_system: StrictStr = Field(min_length=1)
    extra: dict[str, object] = Field(default_factory=dict)

    @field_validator("id")
    @classmethod
    def validate_source_id(cls, value: str) -> str:
        """Ограничить числовые ID диапазоном положительного PostgreSQL bigint."""
        if value.isascii() and value.isdecimal() and int(value) >= 2**63:
            raise ValueError("Идентификатор выходит за диапазон bigint")
        return value

    @model_validator(mode="after")
    def validate_tandem_id(self) -> "DictionaryItem":
        """Не принимать UUID заглушки как исходный ID Тандема."""
        if self.source_system == "tandem" and not self.id.isdecimal():
            raise ValueError("Для Тандема нужен исходный числовой ID")
        return self


class BrsThreshold(BaseModel):
    """Соответствие минимального числа баллов оценке."""

    min_points: StrictInt | Annotated[StrictFloat, Field(allow_inf_nan=False)]
    grade: str


class GradingScale(BaseModel):
    """Шкала оценивания с необязательными проходной оценкой и порогами."""

    id: UUID
    name: str
    values: list[str]
    pass_value: str | None = None
    brs_thresholds: list[BrsThreshold] | None = None


class DictionaryPage(BaseModel):
    """Внутренняя страница справочника с курсором Т2."""

    items: list[DictionaryItem]
    next_cursor: str | None = None
