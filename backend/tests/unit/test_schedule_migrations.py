"""Проверки применения миграций расписания и шкал к временной базе."""

import importlib.util
from pathlib import Path

from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text

from app.models.base import Base
from app.models.courses import DisciplineOffering, FosVersion, RpdVersion
from app.models.curriculum import (
    ElectiveChoice,
    IndividualPlan,
    PlanItem,
    TopicProgress,
    TrajectoryAssignment,
    TrajectoryTransition,
)
from app.models.gradebook import GradebookEntry, GradebookJournalPlan, RetakeHistory, TranscriptSnapshot
from app.models.grading_scale import GradingScale
from app.models.journal import Attendance, AuditRecord, Grade, Lesson, Offering, Statement, StudentRosterLink
from app.models.schedule_dictionary import ScheduleDiscipline, ScheduleGroup, ScheduleRoom, ScheduleTeacher
from app.models.schedule_snapshot import (
    ActiveScheduleSnapshot,
    ScheduleSnapshot,
    SnapshotEntryAcademicGroup,
    SnapshotEntryDiscipline,
    SnapshotEntryRoom,
    SnapshotEntryStudyGroup,
    SnapshotEntryTeacher,
    SnapshotScheduleEntry,
)
from app.models.statement_support import StatementImportRequest
from app.models.teacher_docs import DocApprovalTask, DocAttachment, DocItem, DocRouteStep, DocSedRegistration
from app.models.workload import WorkloadFact, WorkloadPlan, WorkloadSnapshot

BACKEND = Path(__file__).resolve().parents[2]
VERSIONS = BACKEND / "migrations" / "versions"
MODELS = (
    ScheduleSnapshot,
    SnapshotScheduleEntry,
    ActiveScheduleSnapshot,
    ScheduleGroup,
    ScheduleRoom,
    ScheduleTeacher,
    ScheduleDiscipline,
    SnapshotEntryTeacher,
    SnapshotEntryRoom,
    SnapshotEntryStudyGroup,
    SnapshotEntryDiscipline,
    SnapshotEntryAcademicGroup,
    GradingScale,
    Offering,
    Lesson,
    Grade,
    Attendance,
    Statement,
    AuditRecord,
)
CURRICULUM_MODELS = (
    IndividualPlan,
    PlanItem,
    ElectiveChoice,
    TrajectoryAssignment,
    TrajectoryTransition,
    TopicProgress,
)


def load_revision(filename):
    """Загрузить модуль миграции для применения к отдельной временной базе."""
    spec = importlib.util.spec_from_file_location(filename.removesuffix(".py"), VERSIONS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migrations_create_expected_columns_and_are_reversible():
    config = Config(str(BACKEND / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND / "migrations"))
    scripts = ScriptDirectory.from_config(config)
    assert scripts.get_heads() == ["20261224_workload_items"]

    first = load_revision("20261127_01_schedule_snapshot.py")
    second = load_revision("7b44e6b809df_add_grading_scales.py")
    third = load_revision("20261130_01_journal.py")
    fourth = load_revision("20261203_01_bulk_idempotency.py")
    fifth = load_revision("20261206_01_journal_students.py")
    sixth = load_revision("20261206_02_bulk_expiry_seed_upgrade.py")
    seventh = load_revision("20261206_03_attendance_idempotency.py")
    eighth = load_revision("20261208_01_tandem_outbox.py")
    ninth = load_revision("20261212_01_grading_rules.py")
    tenth = load_revision("20261212_02_statement_projection.py")
    outbox = load_revision("20261207_01_outbox.py")
    gradebook = load_revision("20261213_01_gradebook.py")
    progress = load_revision("20261213_03_progress_revision.py")
    retakes = load_revision("20261213_04_retake_result.py")
    journal_plan = load_revision("20261214_01_gradebook_journal_plan.py")
    thesis = load_revision("20261215_01_thesis.py")
    sick_leave = load_revision("20261218_01_sick_leave.py")
    curriculum = load_revision("20261219_01_curriculum.py")
    curriculum_source = load_revision("20261219_02_curriculum_source.py")
    curriculum_activities = load_revision("20261219_03_curriculum_activities.py")
    teacher_docs = load_revision("20261219_04_teacher_docs.py")
    student_requests = load_revision("20261219_05_student_requests.py")
    report_job = load_revision("20261220_01_report_job.py")
    bells = load_revision("20261224_01_bell_catalog.py")
    assert bells.down_revision == report_job.revision
    courses = load_revision("20261224_courses_roster.py")
    assert courses.down_revision == bells.revision
    workload = load_revision("20261224_workload.py")
    items = load_revision("20261224_workload_items.py")
    assert items.down_revision == workload.revision
    assert workload.down_revision == courses.revision
    assert report_job.down_revision == student_requests.revision
    assert student_requests.down_revision == teacher_docs.revision
    assert teacher_docs.down_revision == curriculum_activities.revision
    assert curriculum_activities.down_revision == curriculum_source.revision
    assert curriculum_source.down_revision == curriculum.revision
    assert curriculum.down_revision == sick_leave.revision
    assert sick_leave.down_revision == thesis.revision
    assert thesis.down_revision == journal_plan.revision
    assert journal_plan.down_revision == retakes.revision
    assert retakes.down_revision == progress.revision
    assert progress.down_revision == gradebook.revision
    assert gradebook.down_revision == outbox.revision
    assert outbox.down_revision == tenth.revision
    assert tenth.down_revision == ninth.revision
    assert ninth.down_revision == eighth.revision
    assert eighth.down_revision == seventh.revision
    assert seventh.down_revision == sixth.revision
    assert sixth.down_revision == fifth.revision
    assert fifth.down_revision == fourth.revision
    assert fourth.down_revision == "20261130_01"
    assert first.down_revision is None
    assert second.down_revision == "20261127_01"
    assert third.down_revision == "7b44e6b809df"
    assert Base.metadata.schema == "education"
    assert all(table.schema in {"education", "app"} for table in Base.metadata.tables.values())

    engine = create_engine(
        "sqlite:///:memory:", execution_options={"schema_translate_map": {"education": None, "app": None}}
    )
    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            first.upgrade()
            second.upgrade()
        connection.execute(
            text("INSERT INTO schedule_group (source_id, title) VALUES ('42', 'Тестовая группа')")
        )
        connection.execute(
            text("INSERT INTO schedule_group (source_id, title) VALUES ('43', 'Другая группа')")
        )
        with Operations.context(context):
            third.upgrade()
        assert connection.execute(
            text("SELECT title FROM schedule_group WHERE source_id = '42'")
        ).scalar_one() == ("Тестовая группа")
        inspector = inspect(connection)
        group_column = next(
            column for column in inspector.get_columns("offering") if column["name"] == "group_id"
        )
        assert not group_column["nullable"]
        connection.execute(
            text(
                "INSERT INTO offering (id, curriculum_unit_id, teacher_id, group_id, period_id) "
                "VALUES (:id, :discipline, :teacher, :group_id, :period)"
            ),
            [
                {"id": "1", "discipline": "10", "teacher": "20", "group_id": "42", "period": "40"},
                {"id": "2", "discipline": "10", "teacher": "20", "group_id": "43", "period": "40"},
            ],
        )
        assert set(connection.execute(text("SELECT group_id FROM offering")).scalars()) == {"42", "43"}
        group_fk = next(
            fk for fk in inspector.get_foreign_keys("offering") if fk["constrained_columns"] == ["group_id"]
        )
        assert group_fk["referred_table"] == "schedule_group"
        assert group_fk["referred_columns"] == ["source_id"]
        assert set(inspector.get_table_names()) == {model.__tablename__ for model in MODELS}
        for model in MODELS:
            assert model.__table__.schema == "education"
            columns = {column["name"] for column in inspector.get_columns(model.__tablename__)}
            expected_columns = set(model.__table__.columns.keys())
            if model is Attendance:
                expected_columns.remove("absence_valid")
            if model is Statement:
                # На этом шаге проверяется историческая схема до расширения проекции.
                expected_columns -= set(tenth._COLUMNS) | {
                    "signature_stub",
                    "source_signature_confirmed",
                    "workflow_revision",
                    "local_pending",
                    "pending_workflow_action",
                    "period_generation",
                }
            assert columns == expected_columns
            pk = set(inspector.get_pk_constraint(model.__tablename__)["constrained_columns"])
            assert pk == {column.name for column in model.__table__.primary_key.columns}
        indexes = dict(
            connection.execute(text("SELECT name, sql FROM sqlite_master WHERE type = 'index'")).all()
        )
        for table in ("schedule_group", "schedule_room", "schedule_teacher", "schedule_discipline"):
            index_name = f"ix_{table}_numeric_id"
            assert index_name in indexes
            assert "CAST(source_id AS BIGINT)" in indexes[index_name]
        for index_name in (
            "ix_lesson_offering_date_pair",
            "ix_grade_offering_student",
            "ix_grade_offering_lesson",
            "ix_grade_offering_grade_type",
            "uq_grade_with_lesson",
            "uq_grade_without_lesson",
            "uq_attendance_active",
            "uq_statement_offering_period_version",
            "ix_audit_record_entity_created_at",
        ):
            assert index_name in indexes
        grade_fks = [fk["constrained_columns"] for fk in inspector.get_foreign_keys("grade")]
        assert ["lesson_id"] not in grade_fks
        assert ["lesson_id", "offering_id"] in grade_fks
        # Миграция добавляет две базовые шкалы оценивания («Пятибалльная» и «Зачётная»).
        names = set(connection.execute(text("SELECT name FROM grading_scale")).scalars().all())
        assert names == {"Пятибалльная", "Зачётная"}
        with Operations.context(context):
            fourth.upgrade()
        assert "bulk_request" in inspect(connection).get_table_names()
        with Operations.context(context):
            fifth.upgrade()
        assert "journal_student" in inspect(connection).get_table_names()
        with Operations.context(context):
            sixth.upgrade()
            seventh.upgrade()
            eighth.upgrade()
            ninth.upgrade()
        assert {"grading_rule_snapshot", "grading_student_source"} <= set(
            inspect(connection).get_table_names()
        )
        absence_valid = next(
            column
            for column in inspect(connection).get_columns("attendance")
            if column["name"] == "absence_valid"
        )
        assert not absence_valid["nullable"]
        with Operations.context(context):
            tenth.upgrade()
            outbox.upgrade()
            gradebook.upgrade()
            progress.upgrade()
            retakes.upgrade()
            journal_plan.upgrade()
            thesis.upgrade()
            sick_leave.upgrade()
            curriculum.upgrade()
        legacy_revision = f"tandem-native:{'a' * 64}"
        connection.execute(
            text(
                "INSERT INTO individual_plan "
                "(id, student_id, program_id, year, source_plan_id, source_revision, max_hours, max_credits, "
                "elective_rules, updated_at) VALUES "
                "('1', '2', '3', 2026, 'existing-plan', :revision, 40, 2, '{}', CURRENT_TIMESTAMP)"
            ),
            {"revision": legacy_revision},
        )
        with Operations.context(context):
            curriculum_source.upgrade()
            curriculum_activities.upgrade()
            teacher_docs.upgrade()
            report_job.upgrade()
            bells.upgrade()
            courses.upgrade()
            workload.upgrade()
            items.upgrade()
        assert "bell_catalog" in inspect(connection).get_table_names()
        assert connection.execute(text("SELECT source_kind FROM individual_plan")).scalar_one() == "view"
        inspector = inspect(connection)
        assert {"report_job", "report_schedule"} <= set(inspector.get_table_names())
        assert {column["name"] for column in inspector.get_columns("report_job")} == {
            "id",
            "owner_id",
            "request_hash",
            "request",
            "status",
            "created_at",
            "expires_at",
            "claim_token",
            "claimed_at",
            "file_key",
            "error_code",
        }
        assert {column["name"] for column in inspector.get_columns("report_schedule")} == {
            "id",
            "owner_id",
            "cron_expression",
            "request",
        }
        curriculum_tables = {model.__tablename__ for model in CURRICULUM_MODELS}
        assert curriculum_tables <= set(inspector.get_table_names())
        for model in (
            *CURRICULUM_MODELS,
            DisciplineOffering,
            StudentRosterLink,
            RpdVersion,
            FosVersion,
            DocItem,
            DocRouteStep,
            DocApprovalTask,
            DocAttachment,
            DocSedRegistration,
            WorkloadSnapshot,
            WorkloadPlan,
            WorkloadFact,
        ):
            columns = {column["name"] for column in inspector.get_columns(model.__tablename__)}
            assert columns == set(model.__table__.columns.keys())
        active_plan_index = next(
            index
            for index in inspector.get_indexes("individual_plan")
            if index["name"] == "uq_individual_plan_active_student_year"
        )
        assert active_plan_index["column_names"] == ["student_id", "year"]
        assert active_plan_index["unique"]
        assert str(active_plan_index["dialect_options"]["sqlite_where"]) == "retired_at IS NULL"
        assert {"sick_leave_notification", "sick_leave_notification_batch"} <= set(
            inspect(connection).get_table_names()
        )
        assert "sick_leave_upload" in inspect(connection).get_table_names()
        assert {"sick_leave", "sick_leave_lesson"} <= set(inspect(connection).get_table_names())
        assert {"thesis_work", "thesis_version", "thesis_review"} <= set(
            inspect(connection).get_table_names()
        )
        for model in (GradebookEntry, RetakeHistory, TranscriptSnapshot):
            inspector = inspect(connection)
            columns = {column["name"] for column in inspector.get_columns(model.__tablename__)}
            assert columns == set(model.__table__.columns.keys())
            keys = inspector.get_unique_constraints(model.__tablename__)
            assert ["source", "external_id"] in [key["column_names"] for key in keys]
        inspector = inspect(connection)
        table = GradebookJournalPlan.__tablename__
        assert {column["name"] for column in inspector.get_columns(table)} == set(
            GradebookJournalPlan.__table__.columns.keys()
        )
        assert inspector.get_pk_constraint(table)["constrained_columns"] == ["student_id"]
        assert "outbox_event" in inspect(connection).get_table_names()
        assert {c["name"] for c in inspect(connection).get_columns("statement")} == set(
            Statement.__table__.columns.keys()
        )
        assert {"statement_event", "statement_revision", "statement_period", "statement_file"} <= set(
            inspect(connection).get_table_names()
        )
        assert {
            column["name"] for column in inspect(connection).get_columns("statement_import_request")
        } == set(StatementImportRequest.__table__.columns.keys())
        assert set(
            inspect(connection).get_pk_constraint("statement_import_request")["constrained_columns"]
        ) == {"key", "actor_id"}
        assert "tandem_outbox" in inspect(connection).get_table_names()
        assert "attendance_bulk_request" in inspect(connection).get_table_names()
        with Operations.context(context):
            items.downgrade()
            workload.downgrade()
            courses.downgrade()
            bells.downgrade()
            report_job.downgrade()
            teacher_docs.downgrade()
            curriculum_activities.downgrade()
            curriculum_source.downgrade()
        assert not {"workload_plan", "workload_fact", "workload_snapshot"} & set(
            inspect(connection).get_table_names()
        )
        assert not {"report_job", "report_schedule"} & set(inspect(connection).get_table_names())
        assert not {"discipline_offering", "rpd_version", "fos_version", "student_roster_link"} & set(
            inspect(connection).get_table_names()
        )
        assert (
            connection.execute(text("SELECT source_revision FROM individual_plan")).scalar_one()
            == legacy_revision
        )
        with Operations.context(context):
            curriculum.downgrade()
            sick_leave.downgrade()
            thesis.downgrade()
            journal_plan.downgrade()
            retakes.downgrade()
            progress.downgrade()
            gradebook.downgrade()
            outbox.downgrade()
            tenth.downgrade()
            ninth.downgrade()
            eighth.downgrade()
            seventh.downgrade()
        assert not curriculum_tables & set(inspect(connection).get_table_names())
        assert "statement_revision" not in inspect(connection).get_table_names()
        assert "statement_period" not in inspect(connection).get_table_names()
        assert "statement_file" not in inspect(connection).get_table_names()
        assert "statement_import_request" not in inspect(connection).get_table_names()
        assert "outbox_event" not in inspect(connection).get_table_names()
        assert "tandem_outbox" not in inspect(connection).get_table_names()
        assert "grading_rule_snapshot" not in inspect(connection).get_table_names()
        assert "grading_student_source" not in inspect(connection).get_table_names()
        assert not {"gradebook_entry", "transcript_snapshot", "retake_history", table} & set(
            inspect(connection).get_table_names()
        )
        assert "absence_valid" not in {
            column["name"] for column in inspect(connection).get_columns("attendance")
        }
        assert "attendance_bulk_request" not in inspect(connection).get_table_names()
        assert "bulk_request" in inspect(connection).get_table_names()
        with Operations.context(context):
            sixth.downgrade()
            fifth.downgrade()
            fourth.downgrade()
        assert "bulk_request" not in inspect(connection).get_table_names()
        with Operations.context(context):
            third.downgrade()
        assert set(connection.execute(text("SELECT name FROM grading_scale")).scalars()) == names
        assert connection.execute(
            text("SELECT title FROM schedule_group WHERE source_id = '42'")
        ).scalar_one() == ("Тестовая группа")
        with Operations.context(context):
            second.downgrade()
            first.downgrade()
        assert inspect(connection).get_table_names() == []
    engine.dispose()
