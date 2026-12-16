"""Реальный штатный расчёт HTTP-сводки на свежей PostgreSQL без подмены калькулятора."""

from copy import deepcopy
from datetime import UTC, date, datetime
from math import ceil
from time import perf_counter
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest
from sqlalchemy import select, update
from test_summary_scope_postgres import HEADERS
from test_summary_scope_postgres import world as world

from app.core.summary_deps import get_summary_calculation
from app.domain.brs import AVERAGE_SCRIPT, WEIGHTED_SCRIPT, RuleEvent
from app.main import app
from app.models.grading_rules import GradingStudentSource
from app.models.grading_scale import GradingScale
from app.models.journal import Attendance, Grade, JournalStudent, Lesson, Offering
from app.repositories.grading_rules import GradingRuleRepository
from app.services.brs_calculation import calculation_metrics
from app.services.grading_rule_import import GradingRuleImporter
from app.source.tandem.grading_rules import (
    COEFFICIENTS_SQL,
    EVENTS_SQL,
    JOURNAL_SQL,
    SETTINGS_SQL,
    STUDENTS_SQL,
    GradingRuleSource,
)

pytestmark = pytest.mark.integration


class MetadataSource:
    """Двойник только транспорта метаданных; source-адаптер и штатный расчёт остаются настоящими."""

    def __init__(self, offering, first_lesson, second_lesson, script):
        """Подготовить согласованные ответы исходного журнала без сырого JSON снимка."""
        self.guid = uuid4()
        self.calls = []
        self.event_guids = [uuid4(), uuid4()]
        self.links = {first_lesson: self.event_guids[0], second_lesson: self.event_guids[1]}
        self.rows = {
            JOURNAL_SQL: [
                {
                    "journal_id": "1",
                    "journal_guid": self.guid,
                    "period_id": "2",
                    "period_guid": offering.period_id,
                    "registry_part_guid": offering.curriculum_unit_id,
                    "registry_guid": uuid4(),
                    "owner_id": "4",
                    "grade_scale": "scale5",
                    "group_ids": [offering.group_id],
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
                    ("answer_weight", 100000),
                    ("attendance_weight", 300000),
                    ("control_action_weight", 500000),
                    ("use_brs_in_session", 1),
                ]
            ],
            EVENTS_SQL: [
                {
                    "event_id": "9",
                    "event_guid": str(self.event_guids[0]),
                    "module_id": "10",
                    "kind": "action",
                    "raw_weight": 500000,
                    "weight_owner_id": "9",
                },
                {
                    "event_id": "11",
                    "event_guid": str(self.event_guids[1]),
                    "module_id": "10",
                    "kind": "load",
                    "raw_weight": None,
                    "weight_owner_id": None,
                },
            ],
        }

    async def fetch(self, query, *args):
        """Ответить только на ограниченные запросы метаданных источника."""
        self.calls.append(query)
        if query == STUDENTS_SQL:
            return [
                {
                    "journal_id": str(args[0]),
                    "group_id": str(args[1]),
                    "student_guid": guid,
                    "wpe_id": str(index + 100),
                    "wpe_guid": uuid5(NAMESPACE_URL, str(guid)),
                }
                for index, guid in enumerate(args[2])
            ]
        return deepcopy(self.rows[query])


@pytest.fixture
async def prepared(world, monkeypatch, request):
    """Импортировать выбранные правила настоящим импортёром и включить штатную DI."""
    script = getattr(request, "param", WEIGHTED_SCRIPT)
    monkeypatch.delitem(app.dependency_overrides, get_summary_calculation)
    world.authenticate("student")
    now = datetime.now(UTC)
    async with world.sessions.begin() as session:
        offering = await session.get(Offering, world.offerings[0])
        await session.execute(
            update(GradingScale)
            .where(GradingScale.id == offering.grading_scale_id)
            .values(values=[str(i) for i in range(11)])
        )
        first_lesson = await session.scalar(select(Lesson.id).where(Lesson.offering_id == offering.id))
        second_lesson = uuid4()
        session.add(
            Lesson(
                id=second_lesson,
                offering_id=offering.id,
                date=date.today(),
                pair_number=2,
                lesson_type="lecture",
            )
        )
        await session.flush()
        session.add(
            Grade(
                id=uuid4(),
                offering_id=offering.id,
                lesson_id=second_lesson,
                student_id=world.students[0],
                value="6",
                grade_type="current",
                weight=99,
                created_by=offering.teacher_id,
                created_at=now,
                updated_at=now,
            )
        )
        session.add(
            Attendance(
                id=uuid4(),
                lesson_id=second_lesson,
                student_id=world.students[0],
                status="absent",
                absence_valid=False,
            )
        )
        await session.flush()
        source = MetadataSource(offering, first_lesson, second_lesson, script)
        imported = await GradingRuleImporter(session, GradingRuleSource(source)).import_rules(
            offering.id, source.guid, source.links
        )
    return SimpleNamespace(
        world=world,
        source=source,
        imported=imported,
        second_lesson=second_lesson,
        path=f"/api/v1/journal/offerings/{world.offerings[0]}/summary",
    )


@pytest.mark.parametrize("prepared", [WEIGHTED_SCRIPT, AVERAGE_SCRIPT], indirect=True)
async def test_default_di_returns_calculated_200_for_both_variants(client, prepared):
    """Получить настоящий расчёт обоих скриптов с явной частичностью risk вместо 501."""
    response = await client.get(prepared.path, headers=HEADERS)
    assert response.status_code == 200, response.text
    assert prepared.world.calculation.inputs == []  # прежний проверочный калькулятор не вызывался
    (row,) = response.json()["students"]
    expected = 4.1 if prepared.source.rows[SETTINGS_SQL][0]["script_hash"] == WEIGHTED_SCRIPT else 5.0
    assert row["brs_points"] == pytest.approx(expected)
    assert row["avg"] == 5 and row["grades_count"] == 2
    assert row["risk"] is None and row["risk_status"] == "unknown"
    assert row["calculation_status"] == "partial"
    assert row["risk_reasons"] == ["risk_policy_unconfirmed"]
    assert row["rule_revision"] == prepared.imported.revision
    assert set(prepared.source.calls) == {
        JOURNAL_SQL,
        SETTINGS_SQL,
        COEFFICIENTS_SQL,
        EVENTS_SQL,
        STUDENTS_SQL,
    }


async def test_current_local_edits_change_rating_without_snapshot_refresh(client, prepared):
    """Применить принятые изменения Grade/Attendance, не считая только старый снимок."""
    before = (await client.get(prepared.path, headers=HEADERS)).json()["students"][0]
    async with prepared.world.sessions.begin() as session:
        await session.execute(
            update(Grade).where(Grade.lesson_id == prepared.second_lesson).values(value="10")
        )
        await session.execute(
            update(Attendance)
            .where(Attendance.lesson_id == prepared.second_lesson)
            .values(absence_valid=True)
        )
        # Чужие данные, включая непредставимую оценку, не должны участвовать в личном расчёте.
        await session.execute(
            update(Grade).where(Grade.student_id == prepared.world.students[2]).values(value="not-number")
        )
    response = await client.get(prepared.path, headers=HEADERS)
    assert response.status_code == 200, response.text
    after = response.json()["students"][0]
    assert before["brs_points"] == 4.1 and after["brs_points"] == 6.0
    assert after["absences"] == 0 and after["attendance_percent"] == 100
    assert after["rule_revision"] == before["rule_revision"]


async def test_rule_refresh_changes_revision_and_calculation(client, prepared):
    """Пересчитать по обновлённому снимку и не переиспользовать результат прежней версии."""
    prepared.source.rows[EVENTS_SQL][0]["raw_weight"] = 250000
    async with prepared.world.sessions.begin() as session:
        changed = await GradingRuleImporter(session, GradingRuleSource(prepared.source)).import_rules(
            prepared.world.offerings[0], prepared.source.guid, prepared.source.links
        )
    response = await client.get(prepared.path, headers=HEADERS)
    assert response.status_code == 200
    row = response.json()["students"][0]
    assert row["brs_points"] == 3.1
    assert row["rule_revision"] == changed.revision != prepared.imported.revision


@pytest.mark.parametrize("prepared", [AVERAGE_SCRIPT], indirect=True)
async def test_low_average_does_not_invent_risk_policy(client, prepared):
    """Сохранить низкий рейтинг без неподтверждённого бизнес-решения о риске."""
    async with prepared.world.sessions.begin() as session:
        await session.execute(
            update(Grade).where(Grade.student_id == prepared.world.students[0]).values(value="2")
        )
    row = (await client.get(prepared.path, headers=HEADERS)).json()["students"][0]
    assert row["brs_points"] == 2 and row["risk"] is None and row["risk_status"] == "unknown"


async def test_context_rule_or_mapping_changes_fail_explicitly(client, prepared):
    """Не считать устаревшие правила после перепривязки дисциплины к другому периоду."""
    async with prepared.world.sessions.begin() as session:
        await session.execute(
            update(Offering).where(Offering.id == prepared.world.offerings[0]).values(period_id=uuid4())
        )
    response = await client.get(prepared.path, headers=HEADERS)
    assert response.status_code == 503 and response.json()["code"] == "brs_mapping_inconsistent"


@pytest.mark.parametrize("archived_source_without_lesson", [False, True])
async def test_unmapped_local_grade_is_not_silently_zero(client, prepared, archived_source_without_lesson):
    """Явно отклонить незавершённую привязку текущей оценки, а не вернуть нулевой рейтинг."""
    async with prepared.world.sessions.begin() as session:
        if archived_source_without_lesson:
            offering = await session.get(Offering, prepared.world.offerings[0])
            repository = GradingRuleRepository(session)
            checked = await repository.read(offering)
            archived = RuleEvent(
                source_event_id="999", source_event_guid=uuid4(), module_id="3", kind="action"
            )
            await repository.save(
                offering,
                checked.rules.model_copy(
                    update={
                        "events": (*checked.rules.events, archived),
                        "archived_controls": (archived.source_event_guid,),
                    }
                ),
            )
        await session.execute(
            update(Grade).where(Grade.lesson_id == prepared.second_lesson).values(lesson_id=None)
        )
    response = await client.get(prepared.path, headers=HEADERS)
    assert response.status_code == 503 and response.json()["code"] == "brs_data_inconsistent"


async def test_group_30_summary_p95_300ms(client, prepared):
    """Измерить штатную DI и PostgreSQL для 30 студентов на локальном окружении без внешних сервисов."""
    prepared.world.authenticate("curator")
    now = datetime.now(UTC)
    async with prepared.world.sessions.begin() as session:
        offering = await session.get(Offering, prepared.world.offerings[0])
        first_lesson = await session.scalar(
            select(Lesson.id).where(Lesson.offering_id == offering.id).order_by(Lesson.pair_number)
        )
        for index in range(28):
            identifier = uuid4()
            session.add(JournalStudent(id=identifier, name=f"Тест {index}", group_id=offering.group_id))
            session.add(
                Grade(
                    id=uuid4(),
                    offering_id=offering.id,
                    lesson_id=first_lesson,
                    student_id=identifier,
                    value="5",
                    grade_type="current",
                    created_by=offering.teacher_id,
                    created_at=now,
                    updated_at=now,
                )
            )
        await session.flush()
        await GradingRuleImporter(session, GradingRuleSource(prepared.source)).import_rules(
            offering.id, prepared.source.guid, prepared.source.links
        )
    samples = []
    for index in range(22):
        started = perf_counter()
        response = await client.get(prepared.path, headers=HEADERS)
        elapsed = (perf_counter() - started) * 1000
        assert response.status_code == 200 and len(response.json()["students"]) == 30, response.text
        if index >= 2:
            samples.append(elapsed)
    p95 = sorted(samples)[ceil(0.95 * len(samples)) - 1]
    print(
        f"Local PG18/ASGI summary30 p95={p95:.2f}ms n={len(samples)}; "
        "no external identity/access/source roundtrip"
    )
    assert p95 <= 300
    assert calculation_metrics()["brs_calculations_total"] >= 22


async def test_foreign_source_student_group_is_rejected(client, prepared):
    """Не принять чужую source-группу только из-за совпадения UUID студента."""
    async with prepared.world.sessions.begin() as session:
        await session.execute(
            update(GradingStudentSource)
            .where(
                GradingStudentSource.offering_id == prepared.world.offerings[0],
                GradingStudentSource.student_id == prepared.world.students[0],
            )
            .values(source_group_id=prepared.world.groups[1])
        )
    response = await client.get(prepared.path, headers=HEADERS)
    assert response.status_code == 503 and response.json()["code"] == "brs_mapping_inconsistent"


@pytest.mark.parametrize("script", [WEIGHTED_SCRIPT, AVERAGE_SCRIPT])
async def test_empty_current_journal_keeps_student_and_explicit_risk(client, prepared, script):
    """Не исключать студента без оценок и не выдавать неизвестный риск за false."""
    prepared.source.rows[SETTINGS_SQL][0]["script_hash"] = script
    async with prepared.world.sessions.begin() as session:
        await session.execute(
            update(Grade)
            .where(Grade.student_id == prepared.world.students[0])
            .values(deleted_at=datetime.now(UTC))
        )
        await session.execute(
            update(Attendance)
            .where(Attendance.student_id == prepared.world.students[0])
            .values(deleted_at=datetime.now(UTC))
        )
        await GradingRuleImporter(session, GradingRuleSource(prepared.source)).import_rules(
            prepared.world.offerings[0], prepared.source.guid, prepared.source.links
        )
    response = await client.get(prepared.path, headers=HEADERS)
    assert response.status_code == 200 and len(response.json()["students"]) == 1
    row = response.json()["students"][0]
    assert row["brs_points"] == (0 if script == WEIGHTED_SCRIPT else None)
    assert row["risk"] is None and row["risk_status"] == "unknown"
    assert row["risk_below_admission"] is None
    assert row["risk_reasons"] == ["risk_policy_unconfirmed"]
    if script == AVERAGE_SCRIPT:
        assert row["source_allowed"] is None
