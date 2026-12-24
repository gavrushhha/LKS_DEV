"""Формат записи справочника."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictFloat,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)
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


# PostgreSQL не представляет нулевой символ в text, text[] и строках JSONB.
GradingScaleText = Annotated[str, Field(pattern=r"^[^\u0000]*$")]


class BrsThreshold(BaseModel):
    """Соответствие минимального числа баллов оценке."""

    min_points: StrictInt | Annotated[StrictFloat, Field(allow_inf_nan=False)]
    grade: GradingScaleText = Field(min_length=1)


class GradingScaleFields(BaseModel):
    """Поля и общие правила проверки шаблона шкалы оценивания."""

    model_config = ConfigDict(from_attributes=True)

    name: GradingScaleText = Field(min_length=1)
    values: list[Annotated[GradingScaleText, Field(min_length=1)]] = Field(min_length=1)
    pass_value: GradingScaleText | None = None
    brs_thresholds: list[BrsThreshold] | None = None

    @model_validator(mode="after")
    def validate_scale_values(self) -> "GradingScaleFields":
        """Проверить, что проходная оценка и пороги БРС соответствуют допустимым значениям."""
        allowed = set(self.values)
        if self.pass_value is not None and self.pass_value not in allowed:
            raise ValueError("Проходная оценка должна входить в список значений шкалы")
        if self.brs_thresholds is not None and any(item.grade not in allowed for item in self.brs_thresholds):
            raise ValueError("Оценка порога БРС должна входить в список значений шкалы")
        return self


class GradingScale(GradingScaleFields):
    """Сохранённая шкала с идентификатором."""

    id: UUID


class GradingScaleCreate(GradingScaleFields):
    """Данные нового локального шаблона без назначаемого клиентом идентификатора."""

    model_config = ConfigDict(extra="forbid")


class DictionarySearch(BaseModel):
    """Проверенные параметры поиска по общедоступным полям справочника."""

    model_config = ConfigDict(frozen=True)

    q: str = Field(
        min_length=1,
        max_length=200,
        pattern=r"^[^\u0000]+$",
        description=(
            "Обязательная подстрока в UTF-8 без учёта регистра, включая кириллицу. "
            "После удаления пробелов по краям от 1 до 200 символов без NUL. "
            "Символы %, _, / и обратная косая черта ищутся буквально."
        ),
    )
    limit: int = Field(default=20, ge=1, le=20, description="Максимум результатов без пагинации")

    @field_validator("q", mode="before")
    @classmethod
    def strip_query(cls, value: object) -> object:
        """Убрать пробельные символы до проверки длины."""
        return value.strip() if isinstance(value, str) else value

    @field_validator("limit", mode="before")
    @classmethod
    def validate_limit(cls, value: object) -> object:
        """Отклонить дробную запись, в том числе целые значения вида 1.0."""
        if isinstance(value, str) and value.isascii() and value.isdecimal():
            return value
        if type(value) is int:
            return value
        raise ValueError("Лимит должен быть целым числом от 1 до 20")


class DictionaryResult[T](BaseModel):
    """Ограниченная выборка и признак дополнительных совпадений."""

    items: list[T] = Field(max_length=20)
    truncated: bool
