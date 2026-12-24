"""Синхронизация через штатную команду и фактические SELECT схемы Тандема."""

import asyncio
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import asyncpg
import pytest
from sqlalchemy import func, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.courses import DisciplineOffering
from app.models.curriculum import IndividualPlan, PlanItem
from app.models.journal import JournalStudent, Offering
from app.models.outbox import OutboxEvent
from app.models.schedule_dictionary import ScheduleDiscipline, ScheduleGroup
from app.schemas.curriculum import CurriculumItemSnapshot, CurriculumSnapshot
from app.services.curriculum_import import import_confirmed_plan

pytestmark = pytest.mark.integration
_BACKEND = Path(__file__).resolve().parents[2]

_FIXTURE_SCHEMA = """
CREATE TABLE IF NOT EXISTS source_personrole_t (id bigint PRIMARY KEY, guid_p text);
CREATE OR REPLACE VIEW personrole_t AS
    SELECT id, guid_p FROM source_personrole_t WHERE current_setting('transaction_read_only') = 'on';
CREATE TABLE IF NOT EXISTS student_t (id bigint PRIMARY KEY, educationorgunit_id bigint);
CREATE TABLE IF NOT EXISTS epp_student_eduplanversion_t (
    id bigint PRIMARY KEY, student_id bigint, block_id bigint, customeduplan_id bigint,
    guid_p text, eduplanversion_id bigint, removaldate_p date
);
CREATE TABLE IF NOT EXISTS epp_eduplan_ver_t (
    id bigint PRIMARY KEY, guid_p text, loadpresentationinweeks_p boolean, hoursi_p boolean, hourse_p boolean,
    eduplan_id bigint
);
CREATE TABLE IF NOT EXISTS epp_eduplan_prof_t (id bigint PRIMARY KEY, programsubject_id bigint);
CREATE TABLE IF NOT EXISTS educationorgunit_t (id bigint PRIMARY KEY, educationlevelhighschool_id bigint);
CREATE TABLE IF NOT EXISTS educationlevelshighschool_t (
    id bigint PRIMARY KEY, guid_p text, allowstudents_p boolean, closedate_p date, eduprogramsubject_id bigint
);
CREATE TABLE IF NOT EXISTS epp_eduplan_verblock_t (id bigint PRIMARY KEY, eduplanversion_id bigint);
CREATE TABLE IF NOT EXISTS epp_eduplan_verblock_r_t (id bigint PRIMARY KEY);
CREATE TABLE IF NOT EXISTS epp_eduplan_verblock_s_t (id bigint PRIMARY KEY);
CREATE TABLE IF NOT EXISTS epp_custom_eduplan_t (id bigint PRIMARY KEY, epvblock_id bigint);
CREATE TABLE IF NOT EXISTS epp_student_workplan_t (
    id bigint PRIMARY KEY, studenteduplanversion_id bigint, workplan_id bigint, removaldate_p date
);
CREATE TABLE IF NOT EXISTS epp_workplan_version_t (id bigint PRIMARY KEY, parent_id bigint);
CREATE TABLE IF NOT EXISTS epp_workplan_t (
    id bigint PRIMARY KEY, parent_id bigint, year_id bigint, term_id bigint
);
CREATE TABLE IF NOT EXISTS epp_year_epp_t (id bigint PRIMARY KEY, educationyear_id bigint);
CREATE TABLE IF NOT EXISTS educationyear_t (id bigint PRIMARY KEY, intvalue_p integer);
CREATE TABLE IF NOT EXISTS session_doc_transfer_t (
    id bigint PRIMARY KEY, targetstudent_id bigint, educationyear_id bigint
);
CREATE TABLE IF NOT EXISTS session_doc_slot_t (
    id bigint PRIMARY KEY, document_id bigint, studentwpecaction_id bigint
);
CREATE TABLE IF NOT EXISTS session_mark_t (id bigint PRIMARY KEY, slot_id bigint);
CREATE TABLE IF NOT EXISTS session_transfer_op_t (id bigint PRIMARY KEY, targetmark_id bigint);
CREATE TABLE IF NOT EXISTS epp_student_wpe_part_t (id bigint PRIMARY KEY, studentwpe_id bigint);
CREATE TABLE IF NOT EXISTS epp_student_wpe_t (
    id bigint PRIMARY KEY, student_id bigint, year_id bigint, sourcerow_id bigint, term_id bigint,
    registryelementpart_id bigint, part_id bigint, removaldate_p timestamp
);
CREATE TABLE IF NOT EXISTS epp_year_part_t (
    id bigint PRIMARY KEY, year_id bigint, part_id bigint, guid_p varchar
);
CREATE TABLE IF NOT EXISTS term_t (id bigint PRIMARY KEY, intvalue_p integer);
CREATE TABLE IF NOT EXISTS epp_wprow_t (id bigint PRIMARY KEY, workplan_id bigint, sourcerow_id bigint);
CREATE TABLE IF NOT EXISTS epp_wprow_regel_t (id bigint PRIMARY KEY, registryelementpart_id bigint);
CREATE TABLE IF NOT EXISTS epp_reg_element_part_t (
    id bigint PRIMARY KEY, registryelement_id bigint, guid_p varchar
);
CREATE TABLE IF NOT EXISTS epp_epvrow_base_t (
    id bigint PRIMARY KEY, guid_p text, owner_id bigint, excludedfromload_p boolean
);
CREATE TABLE IF NOT EXISTS epp_epvrow_distr_t (id bigint PRIMARY KEY, title_p text, parent_id bigint);
CREATE TABLE IF NOT EXISTS epp_epvrow_group_im_t (id bigint PRIMARY KEY, size_p integer);
CREATE TABLE IF NOT EXISTS epp_epvrow_regel_t (
    id bigint PRIMARY KEY, registryelementtype_id bigint, registryelement_id bigint
);
CREATE TABLE IF NOT EXISTS epp_c_reg_struct_t (
    id bigint PRIMARY KEY, code_p text, selectedbystudent_p boolean
);
CREATE TABLE IF NOT EXISTS epp_epvrowterm_t (
    id bigint PRIMARY KEY, row_id bigint, term_id bigint, labor_p bigint
);
CREATE TABLE IF NOT EXISTS epp_reg_base_t (id bigint PRIMARY KEY, title_p text, guid_p varchar);
CREATE TABLE IF NOT EXISTS epp_reg_discipline_t (id bigint PRIMARY KEY);
CREATE TABLE IF NOT EXISTS epp_reg_action_practice_t (id bigint PRIMARY KEY);
CREATE TABLE IF NOT EXISTS epp_reg_action_attestation_t (id bigint PRIMARY KEY);
CREATE TABLE IF NOT EXISTS epp_custom_eduplan_row_term_t (
    id bigint PRIMARY KEY, epvrowterm_id bigint, customeduplan_id bigint,
    newterm_id bigint, excluded_p boolean
);
CREATE TABLE IF NOT EXISTS epp_c_loadtype_t (id bigint PRIMARY KEY, code_p text, catalogcode_p text);
CREATE TABLE IF NOT EXISTS epp_epvrowterm_load_t (
    id bigint PRIMARY KEY, rowterm_id bigint, loadtype_id bigint,
    hours_p bigint, hoursi_p bigint, hourse_p bigint
);
"""


@pytest.fixture
async def two_databases():
    """Подключить два разных тестовых контура с репликой схемы источника."""
    source = os.getenv("LKS_CURRICULUM_SOURCE_TEST_DSN")
    target = os.getenv("LKS_CURRICULUM_TEST_DSN")
    if not source or not target:
        if os.getenv("LKS_RUN_INTEGRATION") == "1":
            pytest.fail("Требуются тестовые DSN источника и ЛКС")
        pytest.skip("Требуются тестовые DSN источника и ЛКС")
    source_url, target_url = make_url(source), make_url(target)
    assert source_url.database != target_url.database
    assert (source_url.database or "").endswith("_test")
    assert (target_url.database or "").endswith("_test")
    connection = await asyncpg.connect(
        source_url.set(drivername="postgresql").render_as_string(hide_password=False)
    )
    engine = create_async_engine(target)
    try:
        await connection.execute(_FIXTURE_SCHEMA)
        yield connection, async_sessionmaker(engine, expire_on_commit=False), source, target
    finally:
        await connection.close()
        await engine.dispose()


async def _seed(source, sessions):
    base = (uuid4().int % 10**14) * 100
    student, version, assignment, item, program = (uuid4() for _ in range(5))
    async with source.transaction():
        await source.execute("INSERT INTO source_personrole_t VALUES ($1, $2)", base, str(student))
        await source.execute("INSERT INTO student_t (id) VALUES ($1)", base)
        await source.execute(
            "INSERT INTO epp_eduplan_ver_t VALUES ($1, $2, false, false, false, $1)", base, str(version)
        )
        await source.execute("INSERT INTO epp_eduplan_verblock_t VALUES ($1, $1)", base)
        await source.execute("INSERT INTO epp_eduplan_verblock_r_t VALUES ($1)", base)
        await source.execute("INSERT INTO epp_custom_eduplan_t VALUES ($1, $1)", base)
        await source.execute(
            "INSERT INTO epp_student_eduplanversion_t VALUES ($1, $1, $1, $1, $2, $1, NULL)",
            base,
            str(assignment),
        )
        await source.execute("INSERT INTO educationyear_t VALUES ($1, 2026)", base)
        await source.execute("INSERT INTO epp_year_epp_t VALUES ($1, $1)", base)
        await source.execute(
            "INSERT INTO term_t VALUES ($1, 1), ($2, 2), ($3, 3)", base + 1, base + 2, base + 3
        )
        await source.execute(
            "INSERT INTO epp_workplan_t VALUES ($1, $3, $3, $1), ($2, $3, $3, $2)", base + 1, base + 2, base
        )
        await source.execute("INSERT INTO epp_workplan_version_t VALUES ($1, $2)", base + 4, base + 2)
        await source.execute(
            "INSERT INTO epp_student_workplan_t VALUES ($1, $3, $1, NULL), ($2, $3, $4, NULL)",
            base + 1,
            base + 2,
            base,
            base + 4,
        )
        await source.execute("INSERT INTO epp_epvrow_base_t VALUES ($1, $2, $1, false)", base, str(item))
        await source.execute(
            "INSERT INTO epp_epvrow_distr_t (id, title_p) VALUES ($1, 'Тестовая дисциплина')", base
        )
        await source.execute("INSERT INTO epp_epvrow_regel_t VALUES ($1, $1, $1)", base)
        await source.execute("INSERT INTO epp_reg_base_t VALUES ($1, 'Тестовая дисциплина')", base)
        await source.execute("INSERT INTO epp_reg_discipline_t VALUES ($1)", base)
        await source.execute(
            "INSERT INTO epp_c_reg_struct_t VALUES ($1, 'eppRegistryDiscipline', false)", base
        )
        await source.execute("INSERT INTO epp_reg_element_part_t VALUES ($1, $1)", base)
        await source.execute(
            "INSERT INTO epp_wprow_t VALUES ($1, $2, $1), ($3, $2, NULL)", base, base + 1, base + 5
        )
        await source.execute("INSERT INTO epp_wprow_regel_t VALUES ($1, $1)", base)
        await source.execute(
            "INSERT INTO epp_epvrowterm_t VALUES ($1, $3, $1, 100), ($2, $3, $2, 250)",
            base + 1,
            base + 3,
            base,
        )
        await source.execute(
            "INSERT INTO epp_custom_eduplan_row_term_t VALUES ($1, $2, $1, $3, false)",
            base,
            base + 3,
            base + 2,
        )
        await source.execute(
            "INSERT INTO epp_c_loadtype_t VALUES ($1, '4', 'eppELoadType'), ($2, '4', 'eppALoadType')",
            base,
            base + 4,
        )
        await source.execute(
            "INSERT INTO epp_epvrowterm_load_t VALUES ($1, $1, $4, 3600, 0, 0), "
            "($2, $2, $4, 3600, 0, 0), ($3, $2, $3, 1600, 0, 0)",
            base + 1,
            base + 3,
            base + 4,
            base,
        )
    async with sessions.begin() as session:
        session.add(ScheduleDiscipline(source_id=str(base), title="Тестовая дисциплина"))
    return (
        base,
        student,
        {
            "program_id": str(program),
            "source_version_id": str(version),
            "year": 2026,
            "term_numbers": [1, 2],
            "max_hours": 100,
            "max_credits": "4.00",
            "labor_unit": "credit_hundredths",
        },
    )


async def _invoke(student, rules_file, source, target, *, year=2026):
    return await asyncio.to_thread(
        subprocess.run,  # noqa: S603
        [
            sys.executable,
            "-m",
            "scripts.sync_curriculum",
            "--student-id",
            str(student),
            "--year",
            str(year),
            "--rules",
            str(rules_file),
        ],
        cwd=_BACKEND,
        env=os.environ
        | {
            "APP_ENV": "dev",
            "TANDEM_DB_DSN": source,
            "LKS_DB_DSN": target,
            "TANDEM_POOL_MIN": "1",
            "TANDEM_POOL_MAX": "1",
            "PYTHONIOENCODING": "utf-8",
        },
        capture_output=True,
        encoding="utf-8",
        timeout=15,
    )


async def _read_target(sessions, student):
    async with sessions.begin() as session:
        plan = (
            await session.scalars(select(IndividualPlan).where(IndividualPlan.student_id == student))
        ).one()
        item = (await session.scalars(select(PlanItem).where(PlanItem.plan_id == plan.id))).one()
        events = set(
            (
                await session.scalars(
                    select(OutboxEvent.event_type).where(OutboxEvent.subject == str(plan.id))
                )
            ).all()
        )
        count = len(
            (await session.scalars(select(OutboxEvent.id).where(OutboxEvent.subject == str(plan.id)))).all()
        )
        return plan, item, events, count


async def test_cli_reads_annual_assignment_and_recovers_from_unsupported_option(
    two_databases, tmp_path
) -> None:
    """Пройти CLI, повтор, обновление и резерв без записи в базу источника со стороны команды."""
    source, sessions, source_url, target_url = two_databases
    base, student, rules = await _seed(source, sessions)
    rules_file = tmp_path / "curriculum-rules.json"
    rules_file.write_text(json.dumps(rules), encoding="utf-8")

    assert (await _invoke(student, rules_file, source_url, target_url)).stdout.strip() == "current"
    plan, item, events, count = await _read_target(sessions, student)
    assert (item.hours, str(item.credits), plan.year) == (72, "3.50", 2026)
    assert plan.source_kind == "native"
    assert plan.electives_open_at is None and plan.electives_close_at is None
    assert events == {"curriculum.plan.imported"} and count == 1

    assert (await _invoke(student, rules_file, source_url, target_url)).stdout.strip() == "current"
    same, same_item, _, count = await _read_target(sessions, student)
    assert (same.id, same_item.id, same.source_revision) == (plan.id, item.id, plan.source_revision)
    assert same.source_updated_at > plan.source_updated_at and count == 1

    await source.execute("UPDATE epp_epvrowterm_load_t SET hours_p = 4000 WHERE id = $1", base + 3)
    assert (await _invoke(student, rules_file, source_url, target_url)).stdout.strip() == "current"
    refreshed, new_item, events, count = await _read_target(sessions, student)
    assert new_item.id == item.id and new_item.hours == 76
    assert refreshed.source_revision != same.source_revision
    assert events == {"curriculum.plan.imported", "curriculum.plan.refreshed"} and count == 2

    await source.execute("UPDATE epp_c_reg_struct_t SET selectedbystudent_p = true WHERE id = $1", base)
    result = await _invoke(student, rules_file, source_url, target_url)
    assert result.returncode == 0 and result.stdout.strip().splitlines()[-1] == "cached"
    preserved, preserved_item, _, count = await _read_target(sessions, student)
    assert (
        preserved.source_revision == refreshed.source_revision and preserved_item.hours == 76 and count == 2
    )


@pytest.mark.parametrize(
    "case",
    ["new", "later", "two_terms", "other_student", "other_year", "other_term", "other_part", "removed"],
)
async def test_cli_resolves_effective_offering(two_databases, tmp_path, case) -> None:
    """Связать перенесённую строку версии рабочего плана только по однозначной работе студента."""
    source, sessions, source_url, target_url = two_databases
    base, student, rules = await _seed(source, sessions)
    rules_file = tmp_path / "rules.json"
    rules_file.write_text(json.dumps(rules), encoding="utf-8")
    registry, part, period, offering = (uuid4() for _ in range(4))
    row = base if case == "two_terms" else base + 7
    if row != base:
        await source.execute(
            "INSERT INTO epp_epvrow_base_t VALUES ($1, $2, $3, false)", row, str(uuid4()), base
        )
        await source.execute("INSERT INTO epp_epvrow_distr_t VALUES ($1, 'Вторая строка', NULL)", row)
        await source.execute("INSERT INTO epp_epvrow_regel_t VALUES ($1, $2, $2)", row, base)
        await source.execute("UPDATE epp_epvrowterm_t SET row_id=$1 WHERE id=$2", row, base + 3)
    await source.execute("UPDATE epp_reg_base_t SET guid_p=$1 WHERE id=$2", registry.hex.upper(), base)
    await source.execute("UPDATE epp_reg_element_part_t SET guid_p=$1 WHERE id=$2", str(part), base)
    await source.execute("INSERT INTO epp_wprow_t VALUES ($1, $2, $3)", base + 8, base + 4, row)
    await source.execute("INSERT INTO epp_wprow_regel_t VALUES ($1, $2)", base + 8, base)
    await source.execute(
        "INSERT INTO epp_year_part_t VALUES ($1, $2, $3, $4), ($5, $2, $6, $7)",
        base + 9,
        base,
        base + 10,
        str(period),
        base + 11,
        base + 12,
        str(uuid4()),
    )
    await source.execute(
        "INSERT INTO epp_student_wpe_t VALUES ($1, $1, $1, $1, $2, $1, $3, NULL), "
        "($4, $5, $6, $4, $7, $8, $9, CASE WHEN $10 THEN now() END)",
        base,
        base + 1,
        base + 12,
        base + 8,
        base + int(case == "other_student"),
        base + int(case == "other_year"),
        base + (3 if case == "other_term" else 2),
        base + int(case == "other_part"),
        base + 10,
        case == "removed",
    )
    async with sessions.begin() as session:
        discipline = await session.get(ScheduleDiscipline, str(base))
        discipline.source_guid = str(registry)
        session.add(ScheduleGroup(source_id=str(base)))
        session.add(JournalStudent(id=student, group_id=str(base), name="Студент"))
        await session.flush()
        session.add(
            Offering(
                id=offering, group_id=str(base), curriculum_unit_id=part, teacher_id=uuid4(), period_id=period
            )
        )

    async def read(events=1):
        result = await _invoke(student, rules_file, source_url, target_url)
        assert result.returncode == 0 and result.stdout.strip() == "current", result.stderr
        async with sessions.begin() as session:
            plan = await session.scalar(select(IndividualPlan).where(IndividualPlan.student_id == student))
            items = await session.scalars(select(PlanItem).where(PlanItem.plan_id == plan.id))
            event = select(func.count()).select_from(OutboxEvent).where(OutboxEvent.subject == str(plan.id))
            assert await session.scalar(event) == events
            return plan.source_revision, {item.id: (item.title, item.offering_id) for item in items}

    if case == "later":
        before, old = await read()
        assert all(link is None for _, link in old.values())
    async with sessions.begin() as session:
        session.add(
            DisciplineOffering(
                offering_id=offering,
                registry_id=registry,
                part_id=part,
                active=True,
                title="Учебная дисциплина",
            )
        )
    revision, links = await read()
    if case in {"new", "later"}:
        assert set(links.values()) == {("Тестовая дисциплина", None), ("Вторая строка", offering)}
        assert await read() == (revision, links)
        if case == "later":
            assert revision == before and old.keys() == links.keys()
        else:
            async with sessions.begin() as session:
                (await session.get(DisciplineOffering, offering)).active = False
            assert await read() == (revision, links)
            await source.execute("UPDATE epp_epvrowterm_load_t SET hours_p=4000 WHERE id=$1", base + 1)
            refreshed, after = await read(events=2)
            assert refreshed != revision and after == links
            await source.execute("UPDATE epp_year_part_t SET guid_p=$1 WHERE id=$2", str(uuid4()), base + 9)
            conflict = await _invoke(student, rules_file, source_url, target_url)
            assert conflict.stdout.strip().splitlines()[-1] == "cached"
    else:
        assert all(link is None for _, link in links.values())


async def test_cli_rejects_incomplete_year_without_snapshot(two_databases, tmp_path) -> None:
    """Вернуть 503 без записи при отсутствии периода подтверждённого учебного года."""
    source, sessions, source_url, target_url = two_databases
    _, student, rules = await _seed(source, sessions)
    rules["term_numbers"] = [1, 2, 3]
    rules_file = tmp_path / "curriculum-rules.json"
    rules_file.write_text(json.dumps(rules), encoding="utf-8")
    result = await _invoke(student, rules_file, source_url, target_url)
    assert result.returncode == 1 and "curriculum_source_unavailable" in result.stderr
    async with sessions.begin() as session:
        assert (
            await session.scalar(select(IndividualPlan.id).where(IndividualPlan.student_id == student))
            is None
        )


async def test_cli_standard_limits_require_review_of_credit_transfer(two_databases, tmp_path) -> None:
    """Проверить операцию и целевой учебный год вместо даты документа переноса."""
    source, sessions, source_url, target_url = two_databases
    base, student, rules = await _seed(source, sessions)
    rules["standard_without_credit_transfers"] = True
    rules_file = tmp_path / "curriculum-rules.json"
    rules_file.write_text(json.dumps(rules), encoding="utf-8")
    await source.execute("INSERT INTO session_doc_transfer_t VALUES ($1, $1, $1)", base)
    empty_request = await _invoke(student, rules_file, source_url, target_url)
    assert empty_request.returncode == 0 and empty_request.stdout.strip() == "current", empty_request.stderr

    async with source.transaction():
        await source.execute("INSERT INTO educationyear_t VALUES ($1, 2027)", base + 9)
        await source.execute("INSERT INTO epp_year_epp_t VALUES ($1, $1)", base + 9)
        await source.execute("INSERT INTO epp_student_wpe_t VALUES ($1, $1, $2)", base, base + 9)
        await source.execute("INSERT INTO epp_student_wpe_part_t VALUES ($1, $1)", base)
        await source.execute("INSERT INTO session_doc_slot_t VALUES ($1, $1, $1)", base)
        await source.execute("INSERT INTO session_mark_t VALUES ($1, $1)", base)
        await source.execute("INSERT INTO session_transfer_op_t VALUES ($1, $1)", base)
    future = await _invoke(student, rules_file, source_url, target_url)
    assert future.returncode == 0 and future.stdout.strip() == "current", future.stderr
    before, _, _, _ = await _read_target(sessions, student)

    for target_year in (base, None):
        await source.execute("UPDATE epp_student_wpe_t SET year_id=$1 WHERE id=$2", target_year, base)
        cached = await _invoke(student, rules_file, source_url, target_url)
        assert cached.returncode == 0 and cached.stdout.strip().splitlines()[-1] == "cached"
        preserved, item, _, count = await _read_target(sessions, student)
        assert preserved.source_revision == before.source_revision and item.earned is None and count == 1

    rules.pop("standard_without_credit_transfers")
    rules_file.write_text(json.dumps(rules), encoding="utf-8")
    legacy = await _invoke(student, rules_file, source_url, target_url)
    assert legacy.returncode == 0 and legacy.stdout.strip() == "current", legacy.stderr


async def test_cli_does_not_replace_complete_view_snapshot(two_databases, tmp_path) -> None:
    """Сохранить темы и подтверждённый результат ранее импортированного плана."""
    source, sessions, source_url, target_url = two_databases
    base, student, rules = await _seed(source, sessions)
    assignment_guid = await source.fetchval(
        "SELECT guid_p FROM epp_student_eduplanversion_t WHERE id=$1", base
    )
    item_guid = await source.fetchval("SELECT guid_p FROM epp_epvrow_base_t WHERE id=$1", base)
    confirmed = CurriculumSnapshot(
        student_id=student,
        program_id=UUID(rules["program_id"]),
        year=2026,
        source_plan_id=assignment_guid,
        source_revision=f"tandem-native:{'a' * 64}",
        source_updated_at=datetime.now(UTC) - timedelta(days=1),
        max_hours=100,
        max_credits=Decimal("4.00"),
        items=[
            CurriculumItemSnapshot(
                source_item_id=item_guid,
                discipline_id=str(base),
                title="Тестовая дисциплина",
                hours=72,
                credits=Decimal("3.50"),
                topics={"example": "Тема"},
                earned=True,
            )
        ],
    )
    async with sessions.begin() as session:
        plan_id = await import_confirmed_plan(session, confirmed)
    rules_file = tmp_path / "curriculum-rules.json"
    rules_file.write_text(json.dumps(rules), encoding="utf-8")
    result = await _invoke(student, rules_file, source_url, target_url)
    assert result.returncode == 0 and result.stdout.strip().splitlines()[-1] == "cached"
    plan, item, events, count = await _read_target(sessions, student)
    assert plan.id == plan_id and item.earned is True and item.topics == {"example": "Тема"}
    assert plan.source_kind == "view" and plan.source_revision == confirmed.source_revision
    assert events == {"curriculum.plan.imported"} and count == 1


async def test_cli_refuses_unmatched_workplan_discipline(two_databases, tmp_path) -> None:
    """Отклонить дисциплину без связанной исходной строки или со строкой другого блока."""
    source, sessions, source_url, target_url = two_databases
    base, student, rules = await _seed(source, sessions)
    rules_file = tmp_path / "curriculum-rules.json"
    rules_file.write_text(json.dumps(rules), encoding="utf-8")
    await source.execute("UPDATE epp_wprow_t SET sourcerow_id = NULL WHERE id=$1", base)
    imported = (
        select(func.count())
        .select_from(OutboxEvent)
        .where(OutboxEvent.event_type == "curriculum.plan.imported")
    )
    for part in (base, base + 7):
        await source.execute("UPDATE epp_wprow_regel_t SET registryelementpart_id=$1 WHERE id=$2", part, base)
        async with sessions.begin() as session:
            before_count = await session.scalar(imported)
        refused = await _invoke(student, rules_file, source_url, target_url)
        assert refused.returncode == 1 and "curriculum_source_unavailable" in refused.stderr
        async with sessions.begin() as session:
            assert (
                await session.scalar(select(IndividualPlan.id).where(IndividualPlan.student_id == student))
                is None
            )
            assert await session.scalar(imported) == before_count

    await source.execute("UPDATE epp_wprow_t SET sourcerow_id = $1 WHERE id=$1", base)
    await source.execute("UPDATE epp_wprow_regel_t SET registryelementpart_id=$1 WHERE id=$1", base)
    synced = await _invoke(student, rules_file, source_url, target_url)
    assert synced.returncode == 0 and synced.stdout.strip() == "current"
    before, before_item, _, _ = await _read_target(sessions, student)

    foreign_id = base + 6
    await source.execute("INSERT INTO epp_epvrow_base_t VALUES ($1, $2, $1, false)", foreign_id, str(uuid4()))
    await source.execute("INSERT INTO epp_epvrow_regel_t VALUES ($1, $2, $2)", foreign_id, base)
    for wrong_source, part in ((foreign_id, base), (None, base), (None, base + 7)):
        await source.execute("UPDATE epp_wprow_t SET sourcerow_id=$1 WHERE id=$2", wrong_source, base)
        await source.execute("UPDATE epp_wprow_regel_t SET registryelementpart_id=$1 WHERE id=$2", part, base)
        cached = await _invoke(student, rules_file, source_url, target_url)
        assert cached.returncode == 0 and cached.stdout.strip().splitlines()[-1] == "cached"
        after, after_item, events, count = await _read_target(sessions, student)
        assert after.id == before.id and after.source_revision == before.source_revision and count == 1
        assert after_item.id == before_item.id and events == {"curriculum.plan.imported"}


async def test_cli_requires_matching_effective_term(two_databases, tmp_path) -> None:
    """Сопоставить семестр по номеру с учётом переносов и исключения строки из ИУП."""
    source, sessions, source_url, target_url = two_databases
    base, student, rules = await _seed(source, sessions)
    rules_file = tmp_path / "curriculum-rules.json"
    rules_file.write_text(json.dumps(rules), encoding="utf-8")
    await source.execute("UPDATE epp_epvrowterm_t SET term_id=$1 WHERE id=$2", base + 3, base + 1)
    refused = await _invoke(student, rules_file, source_url, target_url)
    assert refused.returncode == 1 and "curriculum_source_unavailable" in refused.stderr
    async with sessions.begin() as session:
        assert (
            await session.scalar(select(IndividualPlan.id).where(IndividualPlan.student_id == student))
            is None
        )

    await source.execute("INSERT INTO term_t VALUES ($1, 1)", base + 8)
    await source.execute(
        "INSERT INTO epp_custom_eduplan_row_term_t VALUES ($1, $1, $2, $3, false)",
        base + 1,
        base,
        base + 8,
    )
    moved = await _invoke(student, rules_file, source_url, target_url)
    assert moved.returncode == 0 and moved.stdout.strip() == "current", moved.stderr
    before, item, _, _ = await _read_target(sessions, student)
    assert (item.hours, item.credits) == (72, Decimal("3.50"))

    await source.execute("UPDATE epp_custom_eduplan_row_term_t SET excluded_p=true WHERE id=$1", base + 1)
    cached = await _invoke(student, rules_file, source_url, target_url)
    assert cached.returncode == 0 and cached.stdout.strip().splitlines()[-1] == "cached"
    preserved, _, _, count = await _read_target(sessions, student)
    assert (preserved.id, preserved.source_revision, count) == (before.id, before.source_revision, 1)


async def _tandem_row(
    source, *, row_id, block, term, credits, load_type, code=None, parent=None, group_size=None
):
    source_guid = uuid4()
    await source.execute(
        "INSERT INTO epp_epvrow_base_t VALUES ($1, $2, $3, false)", row_id, str(source_guid), block
    )
    await source.execute("INSERT INTO epp_epvrow_distr_t VALUES ($1, 'Учебный элемент', $2)", row_id, parent)
    await source.execute("INSERT INTO epp_epvrowterm_t VALUES ($1, $1, $2, $3)", row_id, term, credits * 100)
    await source.execute(
        "INSERT INTO epp_epvrowterm_load_t VALUES ($1, $1, $2, $3, 0, 0)", row_id, load_type, credits * 3600
    )
    if group_size is not None:
        await source.execute("INSERT INTO epp_epvrow_group_im_t VALUES ($1, $2)", row_id, group_size)
    else:
        await source.execute("INSERT INTO epp_c_reg_struct_t VALUES ($1, $2, false)", row_id, code)
        await source.execute("INSERT INTO epp_epvrow_regel_t VALUES ($1, $1, $1)", row_id)
        await source.execute("INSERT INTO epp_reg_base_t VALUES ($1, 'Учебный элемент')", row_id)
        if code == "eppRegistryAttestation.1":
            await source.execute("INSERT INTO epp_reg_action_attestation_t VALUES ($1)", row_id)
        elif code in {"10", "eppRegistryPractice.1", "eppRegistryPractice.3"}:
            await source.execute("INSERT INTO epp_reg_action_practice_t VALUES ($1)", row_id)
        else:
            await source.execute("INSERT INTO epp_reg_discipline_t VALUES ($1)", row_id)
    return source_guid


async def _link_work_row(source, row_id, workplan_id):
    await source.execute("INSERT INTO epp_reg_element_part_t VALUES ($1, $1)", row_id)
    await source.execute("INSERT INTO epp_wprow_t VALUES ($1, $2, $1)", row_id, workplan_id)
    await source.execute("INSERT INTO epp_wprow_regel_t VALUES ($1, $1)", row_id)


async def test_cli_rejects_wrong_term_with_complete_annual_plan(two_databases, tmp_path) -> None:
    """Проверить рабочую строку даже при полном годовом объёме из исходных строк."""
    source, sessions, source_url, target_url = two_databases
    base, student, rules = await _seed(source, sessions)
    rules |= {"expected_hours": 72, "expected_credits": "3.50"}
    rules_file = tmp_path / "curriculum-rules.json"
    rules_file.write_text(json.dumps(rules), encoding="utf-8")
    wrong_term_row = base + 55
    async with source.transaction():
        await _tandem_row(
            source,
            row_id=wrong_term_row,
            block=base,
            term=base + 3,
            credits=1,
            load_type=base,
            code="eppRegistryDiscipline",
        )
        await _link_work_row(source, wrong_term_row, base + 1)

    refused = await _invoke(student, rules_file, source_url, target_url)
    assert refused.returncode == 1 and "curriculum_source_unavailable" in refused.stderr
    async with sessions.begin() as session:
        assert (
            await session.scalar(select(IndividualPlan.id).where(IndividualPlan.student_id == student))
            is None
        )

    await source.execute("DELETE FROM epp_wprow_t WHERE id=$1", wrong_term_row)
    complete = await _invoke(student, rules_file, source_url, target_url)
    assert complete.returncode == 0 and complete.stdout.strip() == "current", complete.stderr
    _, item, _, _ = await _read_target(sessions, student)
    assert (item.hours, item.credits) == (72, Decimal("3.50"))


async def _shared_block(source, base):
    regular = base + 50
    await source.execute("DELETE FROM epp_eduplan_verblock_r_t WHERE id=$1", base)
    await source.execute("INSERT INTO epp_eduplan_verblock_s_t VALUES ($1)", base)
    await source.execute("INSERT INTO epp_eduplan_verblock_t VALUES ($1, $2)", regular, base)
    await source.execute("INSERT INTO epp_eduplan_verblock_r_t VALUES ($1)", regular)
    await source.execute("UPDATE epp_epvrow_base_t SET owner_id=$1 WHERE id=$2", regular, base)
    return regular


async def test_cli_specialization_with_practice_research_and_canonical_program(
    two_databases, tmp_path
) -> None:
    """Сверить установленный общий блок, каноническую ОП и полный объём первого года."""
    source, sessions, source_url, target_url = two_databases
    base, student, rules = await _seed(source, sessions)
    canonical = uuid4()
    async with source.transaction():
        regular = await _shared_block(source, base)
        await source.execute("UPDATE epp_epvrowterm_t SET labor_p=2900 WHERE id=$1", base + 1)
        await source.execute("UPDATE epp_epvrowterm_t SET labor_p=2500 WHERE id=$1", base + 3)
        await source.execute("UPDATE epp_epvrowterm_load_t SET hours_p=104400 WHERE id=$1", base + 1)
        await source.execute("UPDATE epp_epvrowterm_load_t SET hours_p=90000 WHERE id=$1", base + 3)
        for offset, term, credits, code in (
            (61, 1, 1, "10"),
            (62, 2, 2, "10"),
            (63, 2, 9, "eppRegistryPractice.1"),
            (64, 2, 3, "27"),
        ):
            await _tandem_row(
                source,
                row_id=base + offset,
                block=regular,
                term=base + term,
                credits=credits,
                load_type=base,
                code=code,
            )
            await _link_work_row(source, base + offset, base + (1 if term == 1 else 4))
        await source.execute(
            "INSERT INTO educationlevelshighschool_t VALUES ($1, $2, true, NULL, $1)", base, str(canonical)
        )
        await source.execute("INSERT INTO educationorgunit_t VALUES ($1, $1)", base)
        await source.execute("INSERT INTO epp_eduplan_prof_t VALUES ($1, $1)", base)
        await source.execute("UPDATE student_t SET educationorgunit_id=$1 WHERE id=$1", base)
    async with sessions.begin() as session:
        session.add(ScheduleDiscipline(source_id=str(base + 64), title="Факультатив"))
    rules.pop("program_id")
    rules |= {
        "source_program_id": str(canonical),
        "max_hours": 2376,
        "max_credits": "66",
        "expected_hours": 2376,
        "expected_credits": "66",
    }
    rules_file = tmp_path / "curriculum-rules.json"
    rules_file.write_text(json.dumps(rules), encoding="utf-8")
    result = await _invoke(student, rules_file, source_url, target_url)
    assert result.returncode == 0 and result.stdout.strip() == "current", result.stderr
    async with sessions.begin() as session:
        plan = (
            await session.scalars(select(IndividualPlan).where(IndividualPlan.student_id == student))
        ).one()
        assert plan.program_id == canonical
        items = list(await session.scalars(select(PlanItem).where(PlanItem.plan_id == plan.id)))
        assert sorted((item.kind, item.hours, item.credits) for item in items) == [
            ("discipline", 1944, Decimal(54)),
            ("facultative", 108, Decimal(3)),
            ("practice", 324, Decimal(9)),
            ("research", 36, Decimal(1)),
            ("research", 72, Decimal(2)),
        ]
        assert all(
            item.discipline_id is None and item.source_registry_id
            for item in items
            if item.kind in {"practice", "research"}
        )
    await source.execute("UPDATE educationlevelshighschool_t SET allowstudents_p=false WHERE id=$1", base)
    cached = await _invoke(student, rules_file, source_url, target_url)
    assert cached.returncode == 0 and cached.stdout.strip().splitlines()[-1] == "cached"


async def test_cli_reads_bundled_alternatives_without_double_counting(two_databases, tmp_path) -> None:
    """Прочитать два комплекта элективов и сверить норму второго года без записи выбора."""
    source, sessions, source_url, target_url = two_databases
    base, student, rules = await _seed(source, sessions)
    async with source.transaction():
        regular = await _shared_block(source, base)
        await source.execute("INSERT INTO term_t VALUES ($1, 4)", base + 4)
        await source.execute("INSERT INTO educationyear_t VALUES ($1, 2027)", base + 3)
        await source.execute("INSERT INTO epp_year_epp_t VALUES ($1, $1)", base + 3)
        await source.execute(
            "INSERT INTO epp_workplan_t VALUES ($1, $4, $3, $3), ($2, $4, $3, $5)",
            base + 5,
            base + 6,
            base + 3,
            base,
            base + 4,
        )
        await source.execute(
            "INSERT INTO epp_student_workplan_t VALUES ($1, $3, $1, NULL), ($2, $3, $2, NULL)",
            base + 5,
            base + 6,
            base,
        )
        for offset, term, credits, workplan, category in (
            (60, 3, 21, 5, "eppRegistryDiscipline"),
            (61, 4, 15, 6, "eppRegistryPractice.3"),
            (69, 4, 9, 6, "eppRegistryAttestation.1"),
            (70, 4, 1, 6, "10"),
        ):
            await _tandem_row(
                source,
                row_id=base + offset,
                block=regular,
                term=base + term,
                credits=credits,
                load_type=base,
                code=category,
            )
            await _link_work_row(source, base + offset, base + workplan)
        group_guid = await _tandem_row(
            source, row_id=base + 62, block=regular, term=base + 3, credits=8, load_type=base, group_size=1
        )
        for option_offset in (63, 66):
            await _tandem_row(
                source,
                row_id=base + option_offset,
                block=regular,
                term=base + 3,
                credits=8,
                load_type=base,
                group_size=2,
                parent=base + 62,
            )
            for offset in (option_offset + 1, option_offset + 2):
                await _tandem_row(
                    source,
                    row_id=base + offset,
                    block=regular,
                    term=base + 3,
                    credits=4,
                    load_type=base,
                    code="eppRegistryDiscipline",
                    parent=base + option_offset,
                )
    async with sessions.begin() as session:
        session.add_all(
            ScheduleDiscipline(source_id=str(base + offset), title="Учебный элемент")
            for offset in (60, 64, 65, 67, 68)
        )
    rules |= {
        "year": 2027,
        "term_numbers": [3, 4],
        "max_hours": 1944,
        "max_credits": "54",
        "expected_hours": 1944,
        "expected_credits": "54",
        "elective_group_ids": [str(group_guid)],
    }
    rules_file = tmp_path / "curriculum-rules.json"
    rules_file.write_text(json.dumps(rules), encoding="utf-8")
    result = await _invoke(student, rules_file, source_url, target_url, year=2027)
    assert result.returncode == 0 and result.stdout.strip() == "current", result.stderr
    async with sessions.begin() as session:
        plan = (
            await session.scalars(select(IndividualPlan).where(IndividualPlan.student_id == student))
        ).one()
        items = list(await session.scalars(select(PlanItem).where(PlanItem.plan_id == plan.id)))
        assert plan.elective_rules == {str(group_guid): {"minimum": 1, "maximum": 1}}
        assert plan.electives_open_at is None and plan.electives_close_at is None
        assert len(items) == 8
        assert sorted((item.kind, item.credits) for item in items if item.kind != "discipline") == [
            ("attestation", Decimal(9)),
            ("practice", Decimal(15)),
            ("research", Decimal(1)),
        ]
        optional = [item for item in items if item.elective_group is not None]
        assert sorted(
            sum(item.credits for item in optional if item.elective_option == option)
            for option in {item.elective_option for item in optional}
        ) == [Decimal(8), Decimal(8)]
