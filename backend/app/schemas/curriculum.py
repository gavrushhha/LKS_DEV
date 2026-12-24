"""Контракты учебных планов, источника и траекторий."""

import json
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    model_validator,
)

from app.schemas.gradebook import GradebookOfferingProgress

SourceKey = Annotated[
    str, StringConstraints(min_length=1, max_length=128, pattern=r"^[^\x00\s](?:[^\x00]*[^\x00\s])?$")
]
Title = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500, pattern=r"^[^\x00]+$")
]
DisciplineKey = Annotated[SourceKey, Field(max_length=64)]
Year = Annotated[int, Field(ge=1900, le=9999)]
Hours = Annotated[int, Field(ge=0, le=2_147_483_647)]
Credits = Annotated[Decimal, Field(ge=0, max_digits=8, decimal_places=2)]
ReviewComment = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000, pattern=r"^[^\x00]+$")
]
TrajectoryStatus = Literal["draft", "proposed", "accepted", "rejected", "active", "closed"]
CurriculumSourceKind = Literal["view", "native"]
PlanItemKind = Literal["discipline", "practice", "research", "attestation", "facultative"]


class CurriculumInput(BaseModel):
    """Строгий контракт источника или команды."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class ElectiveRule(CurriculumInput):
    """Границы выбора элементов одной группы элективов."""

    minimum: Annotated[int, Field(ge=0)]
    maximum: Annotated[int, Field(ge=1)]

    @model_validator(mode="after")
    def check_range(self) -> Self:
        """Проверить границы количества выбранных элементов."""
        if self.minimum > self.maximum:
            raise ValueError("Минимум выбора превышает максимум")
        return self


class CurriculumOfferingKey(CurriculumInput):
    """Подтверждённые идентификаторы дисциплины, её части и периода нагрузки."""

    registry_id: UUID
    part_id: UUID
    period_id: UUID


class CurriculumItemSnapshot(CurriculumInput):
    """Подтверждённая строка плана с нагрузкой и перечнем тем."""

    source_item_id: SourceKey
    discipline_id: DisciplineKey | None = None
    kind: PlanItemKind = "discipline"
    source_registry_id: SourceKey | None = None
    title: Title
    hours: Hours
    credits: Credits
    elective_group: SourceKey | None = None
    elective_option: SourceKey | None = None
    topics: dict[SourceKey, Title] = Field(default_factory=dict)
    earned: bool | None = None
    offering_id: UUID | None = None
    # Подсказка для локального сопоставления не меняет отпечаток учебного плана.
    offering_key: CurriculumOfferingKey | None = Field(default=None, exclude=True)

    @model_validator(mode="after")
    def check_references(self) -> Self:
        """Проверить, что категория элемента и его источник согласованы."""
        if self.offering_key is not None and (self.offering_id is not None or self.discipline_id is None):
            raise ValueError("Ключ закрепления допустим только для дисциплины без явной реализации")
        if self.kind in {"discipline", "facultative"}:
            if self.discipline_id is None or self.source_registry_id is not None:
                raise ValueError("Для дисциплины требуется связь со справочником")
        elif (
            self.discipline_id is not None or self.source_registry_id is None or self.offering_id is not None
        ):
            raise ValueError(
                "Для практики, НИР и аттестации требуется запись профильного реестра без offering"
            )
        if self.elective_group is not None and self.kind != "discipline":
            raise ValueError("Вариант выбора должен быть дисциплиной")
        if self.elective_option is not None and self.elective_group is None:
            raise ValueError("Связанный вариант должен принадлежать группе элективов")
        return self


class CurriculumSnapshot(CurriculumInput):
    """Полный подтверждённый снимок плана студента на учебный год."""

    student_id: UUID
    program_id: UUID
    year: Year
    source_plan_id: SourceKey
    source_revision: SourceKey
    source_updated_at: AwareDatetime | None = None
    max_hours: Hours
    max_credits: Credits
    electives_open_at: AwareDatetime | None = None
    electives_close_at: AwareDatetime | None = None
    elective_rules: dict[SourceKey, ElectiveRule] = Field(default_factory=dict)
    items: list[CurriculumItemSnapshot] = Field(min_length=1)

    @model_validator(mode="after")
    def check_structure(self) -> Self:
        """Проверить правила выбора, окно записи и нагрузку обязательной части."""
        if len({item.source_item_id for item in self.items}) != len(self.items):
            raise ValueError("Строки плана повторяются")
        groups: dict[str, set[tuple[bool, str]]] = defaultdict(set)
        for item in self.items:
            if item.elective_group is not None:
                groups[item.elective_group].add(
                    (item.elective_option is not None, item.elective_option or item.source_item_id)
                )
        if groups.keys() != self.elective_rules.keys():
            raise ValueError("Правила выбора должны покрывать все группы элективов")
        if any(len(groups[group]) < rule.maximum for group, rule in self.elective_rules.items()):
            raise ValueError("Максимум выбора больше числа вариантов в группе")
        if (self.electives_open_at is None) != (self.electives_close_at is None) or (
            self.electives_open_at is not None
            and self.electives_close_at is not None
            and self.electives_open_at >= self.electives_close_at
        ):
            raise ValueError("Нужно корректное окно записи")
        mandatory = [
            item for item in self.items if item.elective_group is None and item.kind != "facultative"
        ]
        if sum(item.hours for item in mandatory) > self.max_hours:
            raise ValueError("Обязательные дисциплины превышают лимит часов")
        if sum(item.credits for item in mandatory) > self.max_credits:
            raise ValueError("Обязательные дисциплины превышают лимит зачётных единиц")
        return self


def _contains_nul(value: JsonValue) -> bool:
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, list):
        return any(_contains_nul(item) for item in value)
    if isinstance(value, dict):
        return any("\x00" in key or _contains_nul(item) for key, item in value.items())
    return False


class CreateTrajectory(CurriculumInput):
    """Запрос создать назначение для элемента учебного плана."""

    plan_id: UUID
    item_id: UUID
    kind: DisciplineKey
    payload: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_payload(self) -> Self:
        """Отклонить несовместимый с PostgreSQL JSON назначения."""
        try:
            encoded = json.dumps(self.payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
            invalid = len(encoded) > 65536 or _contains_nul(self.payload)
        except (ValueError, RecursionError) as exc:
            raise ValueError("Некорректные данные назначения") from exc
        if invalid:
            raise ValueError("Данные назначения слишком велики или содержат NUL")
        return self


class RespondTrajectory(CurriculumInput):
    """Комментарий к решению студента по предложению."""

    comment: ReviewComment | None = None


class PlanWorkload(BaseModel):
    """Плановая и подтверждённая заработанная нагрузка."""

    planned_hours: int
    planned_credits: Decimal
    earned_hours: int
    earned_credits: Decimal
    earned_complete: bool


class ElectiveChoiceView(BaseModel):
    """Результат выбора или отмены одного электива."""

    plan_id: UUID
    item_id: UUID
    selected: bool


class TopicProgressView(BaseModel):
    """Название темы и время её выполнения."""

    topic_id: str
    title: str
    done_at: datetime | None


class TrajectoryProposalView(BaseModel):
    """Адресованное студенту предложение траектории для элемента ИУП."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    kind: str
    payload: dict[str, JsonValue]


class PlanItemView(BaseModel):
    """Строка ИУП с включением, темами и согласованными траекториями."""

    id: UUID
    discipline_id: str | None
    kind: PlanItemKind
    source_registry_id: str | None
    title: str
    hours: int
    credits: Decimal
    elective_group: str | None
    elective_option: str | None
    topics: list[TopicProgressView]
    offering_id: UUID | None
    included: bool
    earned: bool | None
    trajectory_ids: list[UUID]
    trajectory_proposals: list[TrajectoryProposalView]


class IndividualPlanView(BaseModel):
    """Проекция индивидуального плана с нагрузкой и окном записи."""

    id: UUID
    student_id: UUID
    program_id: UUID
    year: int
    max_hours: int
    max_credits: Decimal
    electives_open_at: datetime | None
    electives_close_at: datetime | None
    workload: PlanWorkload
    elective_rules: dict[str, ElectiveRule]
    items: list[PlanItemView]


class TrajectoryHistoryView(BaseModel):
    """Запись истории принятия решения по траектории."""

    model_config = ConfigDict(from_attributes=True)

    sequence: int
    actor_id: UUID
    from_status: TrajectoryStatus | None
    to_status: TrajectoryStatus
    comment: str | None
    occurred_at: datetime


class TrajectoryView(BaseModel):
    """Назначение, область и история его согласования."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    plan_id: UUID
    plan_item_id: UUID
    student_id: UUID
    teacher_id: UUID
    kind: str
    payload: dict[str, JsonValue]
    status: TrajectoryStatus
    created_at: datetime
    history: list[TrajectoryHistoryView]


class TrajectoryProgressView(BaseModel):
    """Прогресс тем выделенного элемента в пределах назначения."""

    assignment: TrajectoryView
    topics: list[TopicProgressView]
    gradebook: GradebookOfferingProgress | None = None
