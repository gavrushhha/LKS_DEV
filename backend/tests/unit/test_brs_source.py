"""Проверки source-привязок, вариантов скрипта и разных числовых масштабов."""

from copy import deepcopy
from uuid import uuid4

import pytest

from app.core.errors import ApiError
from app.domain.brs import AVERAGE_SCRIPT, WEIGHTED_SCRIPT
from app.services.brs_calculation import assess_risk
from app.source.tandem.grading_rules import (
    COEFFICIENTS_SQL,
    EVENTS_SQL,
    JOURNAL_SQL,
    SETTINGS_SQL,
    STUDENTS_SQL,
    GradingRuleSource,
    LocalRuleBinding,
    decode_coefficient,
    decode_mark,
)


class SourceRows:
    """Проверочные ответы метаданных без реквизитов и персональных записей."""

    def __init__(self, script=WEIGHTED_SCRIPT):
        """Создать согласованные исходные идентификаторы и настройки."""
        self.guid, self.period, self.part, self.registry, self.event, self.lesson = [
            uuid4() for _ in range(6)
        ]
        self.binding = LocalRuleBinding(uuid4(), self.period, self.part, "5", {self.lesson: self.event})
        self.rows = {
            JOURNAL_SQL: [
                {
                    "journal_id": "1",
                    "journal_guid": self.guid,
                    "period_id": "2",
                    "period_guid": self.period,
                    "registry_part_guid": self.part,
                    "registry_guid": self.registry,
                    "owner_id": "4",
                    "grade_scale": "scale5",
                    "group_ids": ["5"],
                }
            ],
            SETTINGS_SQL: [
                {
                    "settings_id": "7",
                    "orgunit_id": "8",
                    "depth": 1,
                    "script_hash": script,
                    "orgunit_path": ["4", "8"],
                }
            ],
            COEFFICIENTS_SQL: [
                {"code": code, "raw_value": value, "owner_id": "1"}
                for code, value in [
                    ("answer_weight", 0),
                    ("attendance_weight", 300000),
                    ("control_action_weight", 300000),
                    ("use_brs_in_session", 1),
                ]
            ],
            EVENTS_SQL: [
                {
                    "event_id": "9",
                    "event_guid": str(self.event),
                    "module_id": "10",
                    "kind": "action",
                    "raw_weight": 500000,
                    "weight_owner_id": "9",
                }
            ],
        }
        self.calls = []

    async def fetch(self, query, *args):
        """Вернуть ответы выбранного SQL и сохранить параметры для проверки выбора периода."""
        self.calls.append((query, args))
        return deepcopy(self.rows[query])


@pytest.mark.parametrize("script", [WEIGHTED_SCRIPT, AVERAGE_SCRIPT])
async def test_source_selects_supported_variant_and_preserves_zero(script):
    """Выбрать настройки периода и сохранить direct override нуля с происхождением."""
    source = SourceRows(script)
    result = await GradingRuleSource(source).read(source.guid, source.binding)
    assert result.script_hash == script
    assert result.coefficients.answer_weight == 0
    assert result.coefficients.owners["answer_weight"] == "1"
    assert result.events[0].weight == 50
    assert result.events[0].lesson_id == source.lesson
    assert (SETTINGS_SQL, (4, 2)) in source.calls
    assert result.coefficients.attendance_weight == 30


async def test_missing_effective_coefficient_does_not_invent_runtime_defaults():
    """Не подменять отсутствующий effective setting числами из метода инициализации скрипта."""
    source = SourceRows()
    source.rows[COEFFICIENTS_SQL] = source.rows[COEFFICIENTS_SQL][:1]
    with pytest.raises(ApiError) as error:
        await GradingRuleSource(source).read(source.guid, source.binding)
    assert error.value.code == "brs_rules_unavailable"


@pytest.mark.parametrize("field", ["period_id", "curriculum_unit_id", "group_id"])
async def test_source_rejects_unrelated_local_binding(field):
    """Не перенести правила другой дисциплины, периода или группы по переданному GUID."""
    source = SourceRows()
    values = vars(source.binding) | {field: "999" if field == "group_id" else uuid4()}
    with pytest.raises(ApiError) as error:
        await GradingRuleSource(source).read(source.guid, LocalRuleBinding(**values))
    assert error.value.code == "brs_mapping_inconsistent"


@pytest.mark.parametrize("mode", ["unknown_script", "no_settings", "ambiguous", "foreign_event"])
async def test_source_never_falls_back_to_arbitrary_rules(mode):
    """Не заменять неизвестную версию либо неоднозначную связь подходящим произвольным скриптом."""
    source = SourceRows()
    if mode == "unknown_script":
        source.rows[SETTINGS_SQL][0]["script_hash"] = "f" * 32
    elif mode == "no_settings":
        source.rows[SETTINGS_SQL] = []
    elif mode == "ambiguous":
        source.rows[SETTINGS_SQL].append(source.rows[SETTINGS_SQL][0] | {"settings_id": "77"})
    else:
        source.rows[EVENTS_SQL][0]["event_guid"] = str(uuid4())
    with pytest.raises(ApiError):
        await GradingRuleSource(source).read(source.guid, source.binding)


def test_raw_mark_and_coefficient_have_different_scales():
    """Повторить подтверждённые метаданные одного живого контроля без raw-артефактов."""
    assert decode_mark(1000) == 10
    assert decode_coefficient(500000) == 50
    assert decode_mark(None) is None and decode_coefficient(None) is None


@pytest.mark.parametrize("wrong", [None, "journal_id", "group_id", "student_guid", "missing"])
async def test_source_student_link_is_bounded_and_checks_journal_and_group(wrong):
    """Подтвердить связь запрошенного GUID с конкретным журналом и группой без ФИО."""
    source = SourceRows()
    rules = await GradingRuleSource(source).read(source.guid, source.binding)
    student = uuid4()
    row = {"journal_id": "1", "group_id": "5", "student_guid": student, "wpe_id": "11", "wpe_guid": uuid4()}
    if wrong in {"journal_id", "group_id"}:
        row[wrong] = "999"
    elif wrong == "student_guid":
        row[wrong] = uuid4()
    source.rows[STUDENTS_SQL] = [] if wrong == "missing" else [row]
    if wrong:
        with pytest.raises(ApiError):
            await GradingRuleSource(source).read_students(rules, "5", (student,))
    else:
        links = await GradingRuleSource(source).read_students(rules, "5", (student,))
        assert links[0].student_guid == student
        assert source.calls[-1] == (STUDENTS_SQL, (1, 5, [student]))


@pytest.mark.parametrize(
    ("points", "numerator", "denominator", "expected"),
    [
        (True, None, None, True),
        (False, None, None, None),
        (None, None, None, None),
        (False, 1, 4, False),
        (False, 1, 3, True),
        (None, 1, 3, True),
        (None, 1, 4, None),
        (False, 0, 0, None),
    ],
)
def test_three_valued_risk_requires_confirmed_attendance_basis(points, numerator, denominator, expected):
    """Проверить OR и строгую границу 4*N>D при заранее согласованных счётчиках, не назначая их источник."""
    risk, reasons = assess_risk(points, numerator, denominator)
    assert risk is expected
    if risk is None:
        assert reasons
