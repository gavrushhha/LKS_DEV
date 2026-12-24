"""Реальные HTTP-переходы, версии шаблонов и risk по подтверждённым локальным фактам."""

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, func, select, text, update
from test_brs_summary_postgres import prepared as _prepared
from test_summary_scope_postgres import world as world

from app.core.access_deps import get_access_client
from app.core.deps import User, get_current_user
from app.domain.brs import AVERAGE_SCRIPT
from app.domain.rules import grade_etag
from app.integrations.access import AccessClient
from app.main import app
from app.models.grading_management import GradingScaleVersion, OfferingGradingRevision
from app.models.grading_rules import GradingAttendanceBasis
from app.models.grading_scale import GradingScale
from app.models.journal import Attendance, AuditRecord, Grade, Lesson, Offering, Statement
from app.models.tandem_outbox import TandemOutbox
from app.repositories.grading_rules import GradingRuleRepository
from app.services.grading_rule_import import GradingRuleImporter
from app.source.tandem.grading_rules import EVENTS_SQL, SETTINGS_SQL, GradingRuleSource

prepared = _prepared
pytestmark = pytest.mark.integration


@pytest.fixture
async def management(prepared, monkeypatch):
    """Оставить настоящие HTTP/DI/БД/калькулятор, подменив внешние identity/access."""
    context = SimpleNamespace(user=None)
    async with prepared.world.sessions() as session:
        offering = await session.get(Offering, prepared.world.offerings[0])
    context.offering = offering
    context.path = f"/api/v1/journal/offerings/{offering.id}/grading-scheme"
    context.prepared = prepared
    context.sessions = prepared.world.sessions
    # Scope-фикстура намеренно содержала чужие строки; отдельные отрицательные кейсы добавят их явно.
    async with prepared.world.sessions.begin() as session:
        await session.execute(delete(Grade).where(Grade.student_id == prepared.world.students[2]))
        await session.execute(delete(Attendance).where(Attendance.student_id == prepared.world.students[2]))
    context.admin = uuid4()
    context.methodist = uuid4()

    def login(role="admin", *, zone=True, identifier=None, deny=()):
        identifier = identifier or (
            offering.teacher_id
            if role == "teacher"
            else context.admin
            if role == "admin"
            else context.methodist
        )
        if role == "student":
            identifier = prepared.world.students[0]
        context.user = User(
            str(identifier),
            role,
            (role,),
            schedule_group_ids=(offering.group_id,) if role in {"student", "curator"} else (),
            managed_group_ids=(offering.group_id,) if zone else (),
            managed_offering_ids=(offering.id,) if zone else (),
            schedule_child_ids=(str(prepared.world.students[0]),) if role == "parent" else (),
            journal_child_group_ids=(offering.group_id,) if role == "parent" else (),
        )

        async def decision(user_id, kind, resource_id, action):
            return (kind, resource_id, action) not in deny and action not in deny

        access = AccessClient(AsyncMock(has_access=AsyncMock(side_effect=decision)))
        monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: context.user)
        monkeypatch.setitem(app.dependency_overrides, get_access_client, lambda: access)

    context.login = login
    login()
    return context


async def assign_edit(client, management):
    """Создать draft настоящими endpoints и задать допустимую сумму весов."""
    response = await client.post(
        management.path, json={"scale_id": str(management.offering.grading_scale_id)}
    )
    assert response.status_code == 200, response.text
    identifier = response.json()["revision_id"]
    body = {
        "answer_weight": 10,
        "attendance_weight": 10,
        "control_action_weight": 30,
        "use_brs_in_session": True,
        "event_weights": {str(management.prepared.source.event_guids[0]): 50},
    }
    response = await client.patch(management.path, json=body)
    assert response.status_code == 200, response.text
    return identifier, body


async def action(client, management, identifier, verb, reason=None):
    """Выполнить явно выбранный переход текущей редакции."""
    return await client.post(management.path + "/" + verb, json={"revision_id": identifier, "reason": reason})


async def test_full_workflow_and_explicit_apply_do_not_update_statement_or_source(client, management):
    """Пройти роли, согласование и apply, сохраняя черновую ведомость и запрет source-публикации."""
    identifier, body = await assign_edit(client, management)
    management.login("teacher")
    assert (await client.patch(management.path, json=body)).status_code == 200
    assert (await action(client, management, identifier, "submit")).status_code == 200
    assert (await client.patch(management.path, json=body)).status_code == 409
    management.login("methodist")
    assert (await action(client, management, identifier, "approve")).status_code == 200
    statement_id = uuid4()
    async with management.sessions.begin() as session:
        await session.execute(text("SET LOCAL lks.tandem_capture = 'on'"))
        session.add(
            Statement(
                id=statement_id,
                offering_id=management.offering.id,
                period_id=management.offering.period_id,
                status="draft",
                version=1,
                rows=[{"rating": 9}],
            )
        )
    async with management.sessions() as session:
        outbox_before = await session.scalar(select(func.count()).select_from(TandemOutbox))
    response = await action(client, management, identifier, "apply")
    assert response.status_code == 200, response.text
    summary = await client.get(
        management.prepared.path, params={"student_id": str(management.prepared.world.students[0])}
    )
    assert summary.status_code == 200
    assert summary.json()["students"][0]["brs_points"] == 3.1
    assert summary.json()["students"][0]["risk_below_admission"] is None
    async with management.sessions() as session:
        assert (await session.get(Statement, statement_id)).rows == [{"rating": 9}]
        assert await session.scalar(select(func.count()).select_from(TandemOutbox)) == outbox_before
    data = (await client.get(management.path)).json()
    assert data["rules"]["origin"] == "local_approved" and data["revisions"][-1]["active"] is True


async def test_self_approval_and_missing_approval_grant_are_denied(client, management):
    """Одна роль admin не заменяет полномочие УО и не разрешает согласовать свою редакцию."""
    identifier, _ = await assign_edit(client, management)
    assert (await action(client, management, identifier, "submit")).status_code == 200
    response = await action(client, management, identifier, "approve")
    assert response.status_code == 403 and response.json()["code"] == "self_approval_forbidden"
    management.login("methodist", deny=("approve",))
    assert (await action(client, management, identifier, "approve")).status_code == 403


async def test_return_preserves_history_and_requires_reason(client, management):
    """Создать новую draft-редакцию после возврата, сохранив review-историю."""
    identifier, body = await assign_edit(client, management)
    assert (await action(client, management, identifier, "submit")).status_code == 200
    management.login("methodist")
    assert (await action(client, management, identifier, "return", " ")).status_code == 400
    response = await action(client, management, identifier, "return", "Исправить настройки")
    assert response.status_code == 200 and response.json()["revision_id"] != identifier
    data = (await client.get(management.path)).json()["revisions"]
    assert [row["status"] for row in data] == ["returned", "draft"]
    assert (await client.patch(management.path, json=body)).status_code == 200


@pytest.mark.parametrize(
    "role,zone",
    [("student", True), ("curator", True), ("parent", True), ("methodist", False)],
)
async def test_assign_rejects_reader_and_unmanaged_methodist(client, management, role, zone):
    """Не перенести curator/обычные group IDs или пустую managed-зону в право назначения."""
    management.login(role, zone=zone)
    response = await client.post(
        management.path, json={"scale_id": str(management.offering.grading_scale_id)}
    )
    assert response.status_code == 403


@pytest.mark.parametrize("status", ["formed", "signed", "closed", "unmapped"])
@pytest.mark.parametrize("operation", ["assign", "edit", "submit", "apply", "unlink", "delete"])
async def test_scheme_mutations_do_not_bypass_statement_state(client, management, status, operation):
    """Все редакторы и переходы соблюдают актуальный state-gate после offering lock."""
    identifier, body = await assign_edit(client, management)
    async with management.sessions.begin() as session:
        session.add(
            Statement(
                source_guid=uuid4(),
                offering_id=management.offering.id,
                period_id=management.offering.period_id,
                version=1,
                status=status,
                rows=[],
            )
        )
        session.add(
            Statement(
                source_guid=uuid4(),
                offering_id=management.offering.id,
                period_id=management.offering.period_id,
                version=2,
                status="draft",
                rows=[],
            )
        )
    if operation == "assign":
        response = await client.post(
            management.path, json={"scale_id": str(management.offering.grading_scale_id)}
        )
    elif operation == "edit":
        response = await client.patch(management.path, json=body)
    elif operation == "delete":
        response = await client.delete(management.path)
    elif operation == "unlink":
        response = await client.post(management.path + "/unlink")
    else:
        response = await action(client, management, identifier, operation)
    assert response.status_code == (503 if status == "unmapped" else 403), response.text


async def test_used_template_is_immutable_until_explicit_approved_migration(client, management):
    """PATCH версии не перевешивает offering; архивирование не ломает историческое чтение."""
    old = management.offering.grading_scale_id
    payload = {"name": "Новая версия", "values": [str(i) for i in range(11)]}
    response = await client.patch(f"/api/v1/grading-scales/{old}", json=payload)
    assert response.status_code == 201, response.text
    version = response.json()
    assert version["family_id"] == str(old) and version["version"] == 2 and version["id"] != str(old)
    async with management.sessions() as session:
        assert (await session.get(Offering, management.offering.id)).grading_scale_id == old
    assert (await client.delete(f"/api/v1/grading-scales/{old}")).status_code == 409
    assert (await client.post(f"/api/v1/grading-scales/{old}/archive")).status_code == 200
    assert (await client.get(f"/api/v1/grading-scales/{old}")).json()["archived"] is True
    catalog = (await client.get("/api/v1/dictionaries/grading-scales", params={"q": "Версия"})).json()
    assert catalog
    assert str(old) not in {row["id"] for row in catalog}
    assert (await client.delete(f"/api/v1/grading-scales/{version['id']}")).status_code == 204


@pytest.mark.parametrize("role", ["student", "teacher", "curator", "parent"])
async def test_template_mutation_roles_do_not_follow_read_scope(client, management, role):
    """D07 чтение не даёт изменения шаблона."""
    management.login(role)
    response = await client.patch(
        f"/api/v1/grading-scales/{management.offering.grading_scale_id}",
        json={"name": "Запрещено", "values": ["3", "4"]},
    )
    assert response.status_code == 403


async def test_incompatible_scale_never_migrates_existing_grades(client, management):
    """Проверить все оценки до назначения, без автоматической конвертации."""
    response = await client.post("/api/v1/grading-scales", json={"name": "Несовместимая", "values": ["0"]})
    assert response.status_code == 201, response.text
    result = await client.post(management.path, json={"scale_id": response.json()["id"]})
    assert result.status_code == 409 and result.json()["code"] == "grading_scale_incompatible"


async def test_source_refresh_does_not_automatically_override_applied_local_weights(client, management):
    """Новый импорт создаёт новую основу, но не применяет её поверх approved-версии."""
    identifier, _ = await assign_edit(client, management)
    assert (await action(client, management, identifier, "submit")).status_code == 200
    management.login("methodist")
    assert (await action(client, management, identifier, "approve")).status_code == 200
    assert (await action(client, management, identifier, "apply")).status_code == 200
    management.prepared.source.rows[EVENTS_SQL][0]["raw_weight"] = 250000
    async with management.sessions.begin() as session:
        await GradingRuleImporter(session, GradingRuleSource(management.prepared.source)).import_rules(
            management.offering.id, management.prepared.source.guid, management.prepared.source.links
        )
    response = await client.get(
        management.prepared.path, params={"student_id": str(management.prepared.world.students[0])}
    )
    assert response.status_code == 200 and response.json()["students"][0]["brs_points"] == 3.1


def basis_body(student, lesson, *, is_class=True):
    """Подготовить явные локальные факты, а не поддельную metadata Тандема."""
    return {
        "student_id": str(student),
        "lesson_id": str(lesson),
        "is_class": is_class,
        "required": True,
        "cancelled": False,
        "completed": True,
        "completed_at": (datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
    }


async def confirm_basis(client, management, extra=None):
    """Подтвердить базовые события и необязательное локальное extra через защищённый HTTP."""
    async with management.sessions.begin() as session:
        first = await session.scalar(
            select(Lesson.id).where(Lesson.offering_id == management.offering.id).order_by(Lesson.pair_number)
        )
        # Дата занятия должна предшествовать подтверждению в часовом поясе журнала.
        lessons = [first, management.prepared.second_lesson]
        if extra is not None:
            lessons.append(extra)
        await session.execute(
            update(Lesson)
            .where(Lesson.id.in_(lessons))
            .values(date=datetime.now(UTC).date() - timedelta(days=2))
        )
    student = management.prepared.world.students[0]
    items = [
        basis_body(student, first, is_class=False),
        basis_body(student, management.prepared.second_lesson),
    ]
    if extra:
        items.append(basis_body(student, extra))
    response = await client.put(
        f"/api/v1/journal/offerings/{management.offering.id}/attendance-basis",
        json={"items": items, "reason": "Подтверждение проведённых занятий"},
    )
    assert response.status_code == 200, response.text
    assert {item["provenance"] for item in response.json()} == {"local_confirmation"}
    return response


@pytest.mark.parametrize("status", ["present", "late", "absent"])
async def test_confirmed_basis_does_not_approve_risk_policy(client, management, status):
    """Сохранить факты и происхождение без универсального решения о риске."""
    await confirm_basis(client, management)
    async with management.sessions.begin() as session:
        await session.execute(
            update(Attendance)
            .where(
                Attendance.student_id == management.prepared.world.students[0],
                Attendance.lesson_id == management.prepared.second_lesson,
            )
            .values(status=status)
        )
    response = await client.get(
        management.prepared.path, params={"student_id": str(management.prepared.world.students[0])}
    )
    assert response.status_code == 200, response.text
    row = response.json()["students"][0]
    assert row["risk"] is None and row["risk_status"] == "unknown"
    assert row["risk_reasons"] == ["risk_policy_unconfirmed"]
    assert row["risk_basis"]["confirmed_denominator"] == 1
    assert row["risk_basis"]["provenance"] == ["local_confirmation"]


@pytest.mark.parametrize("extra_status", [None, "present", "absent"])
async def test_extra_lesson_business_risk_without_changing_script_points(client, management, extra_status):
    """Учитывать unmapped extra без двойного mapped, сохраняя source-формулу БРС."""
    extra = uuid4()
    student = management.prepared.world.students[0]
    async with management.sessions.begin() as session:
        session.add(
            Lesson(
                id=extra,
                offering_id=management.offering.id,
                date=date.today() - timedelta(days=1),
                pair_number=3,
                lesson_type="lecture",
                extra=True,
            )
        )
        await session.execute(
            update(Attendance).where(Attendance.student_id == student).values(status="present")
        )
        await session.flush()
        if extra_status:
            session.add(Attendance(id=uuid4(), lesson_id=extra, student_id=student, status=extra_status))
    before = (
        await client.get(
            management.prepared.path, params={"student_id": str(management.prepared.world.students[0])}
        )
    ).json()["students"][0]["brs_points"]
    await confirm_basis(client, management, extra)
    response = await client.get(
        management.prepared.path, params={"student_id": str(management.prepared.world.students[0])}
    )
    assert response.status_code == 200, response.text
    row = response.json()["students"][0]
    assert row["brs_points"] == before
    assert row["risk"] is None and row["risk_basis"]["confirmed_denominator"] == 2
    assert row["risk_basis"]["unmarked_lessons"] == int(extra_status is None)


@pytest.mark.parametrize("status", ["formed", "signed", "closed"])
async def test_basis_confirmation_cannot_bypass_fixation(client, management, status):
    """Не менять подтверждённое основание после фиксации даже admin."""
    async with management.sessions.begin() as session:
        session.add(
            Statement(
                offering_id=management.offering.id,
                period_id=management.offering.period_id,
                status=status,
                version=1,
                rows=[],
            )
        )
    response = await client.put(
        f"/api/v1/journal/offerings/{management.offering.id}/attendance-basis",
        json={
            "items": [basis_body(management.prepared.world.students[0], management.prepared.second_lesson)],
            "reason": "Подтверждение",
        },
    )
    assert response.status_code == 409
    async with management.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(GradingAttendanceBasis)) == 0


async def test_basis_rejects_foreign_student_and_spoofed_provenance(client, management):
    """Не принимать чужой контингент, подставленного автора или имя Тандема от клиента."""
    item = basis_body(management.prepared.world.students[2], management.prepared.second_lesson)
    path = f"/api/v1/journal/offerings/{management.offering.id}/attendance-basis"
    assert (await client.put(path, json={"items": [item], "reason": "Подтверждение"})).status_code == 403
    item["student_id"] = str(management.prepared.world.students[0])
    item["provenance"] = "tandem"
    assert (await client.put(path, json={"items": [item], "reason": "Подтверждение"})).status_code == 400


async def test_self_return_has_no_new_draft_or_successful_audit(client, management):
    """Автор review-редакции не возвращает её себе вместо независимого согласующего."""
    identifier, _ = await assign_edit(client, management)
    assert (await action(client, management, identifier, "submit")).status_code == 200
    async with management.sessions() as session:
        count = await session.scalar(select(func.count()).select_from(AuditRecord))
    response = await action(client, management, identifier, "return", "Возвращаю себе")
    assert response.status_code == 403
    async with management.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(OfferingGradingRevision)) == 1
        assert await session.scalar(select(func.count()).select_from(AuditRecord)) == count


@pytest.mark.parametrize("defect", ["lesson", "student"])
async def test_apply_rejects_incompatible_current_mapping_atomically(client, management, defect):
    """Несовместимая current/control связь не становится applied даже при допустимой оценке."""
    identifier, _ = await assign_edit(client, management)
    assert (await action(client, management, identifier, "submit")).status_code == 200
    management.login("methodist")
    assert (await action(client, management, identifier, "approve")).status_code == 200
    async with management.sessions.begin() as session:
        grade = await session.scalar(
            select(Grade).where(Grade.student_id == management.prepared.world.students[0])
        )
        if defect == "lesson":
            grade.lesson_id = None
        else:
            grade.student_id = management.prepared.world.students[2]
    async with management.sessions() as session:
        count = await session.scalar(select(func.count()).select_from(AuditRecord))
    response = await action(client, management, identifier, "apply")
    assert response.status_code == 409 and response.json()["code"] == "grading_data_incompatible"
    async with management.sessions() as session:
        revision = await session.get(OfferingGradingRevision, UUID(identifier))
        assert revision.status == "approved"
        assert await session.scalar(select(func.count()).select_from(AuditRecord)) == count


async def test_compatible_final_grade_without_lesson_does_not_block_apply(client, management):
    """Итоговая оценка не обязана иметь колонку текущего журнала."""
    identifier, _ = await assign_edit(client, management)
    assert (await action(client, management, identifier, "submit")).status_code == 200
    management.login("methodist")
    assert (await action(client, management, identifier, "approve")).status_code == 200
    async with management.sessions.begin() as session:
        now = datetime.now(UTC)
        session.add(
            Grade(
                id=uuid4(),
                offering_id=management.offering.id,
                student_id=management.prepared.world.students[0],
                value="4",
                grade_type="exam",
                lesson_id=None,
                created_by=management.offering.teacher_id,
                created_at=now,
                updated_at=now,
            )
        )
    assert (await action(client, management, identifier, "apply")).status_code == 200


@pytest.mark.parametrize("role", ["student", "parent", "teacher", "curator"])
async def test_historical_applied_archived_scale_preserves_only_related_read(client, management, role):
    """Не потерять старую applied-версию и не раскрыть семейство или чужое offering."""
    old = management.offering.grading_scale_id
    current, unpublished = uuid4(), uuid4()
    async with management.sessions.begin() as session:
        offering = await session.get(Offering, management.offering.id)
        checked = await GradingRuleRepository(session).read(offering)
        session.add_all(
            [
                GradingScale(id=key, name="Версия", values=[str(i) for i in range(11)])
                for key in (current, unpublished)
            ]
        )
        await session.flush()
        session.add_all(
            [
                GradingScaleVersion(
                    scale_id=key,
                    family_id=old,
                    version=index + 1,
                    archived=key == old,
                    created_by=management.admin,
                    created_at=datetime.now(UTC),
                )
                for index, key in enumerate((old, current, unpublished))
            ]
        )
        session.add(
            OfferingGradingRevision(
                id=uuid4(),
                offering_id=offering.id,
                version=1,
                scale_id=old,
                status="applied",
                payload=checked.rules.model_dump(mode="json"),
                source_revision=checked.revision,
                created_by=management.admin,
                edited_by=management.admin,
                approved_by=management.methodist,
                created_at=datetime.now(UTC),
                reason=None,
            )
        )
        offering.grading_scale_id = current
    management.login(role)
    response = await client.get(f"/api/v1/grading-scales/{old}")
    assert response.status_code == 200 and response.json()["archived"] is True
    response = await client.get("/api/v1/grading-scales", params={"scale_id": str(unpublished)})
    assert response.status_code == 200 and response.json() == []
    response = await client.get(
        "/api/v1/grading-scales",
        params={"scale_id": str(old), "offering_id": str(management.prepared.world.offerings[3])},
    )
    assert response.status_code == 403 or response.status_code == 200 and response.json() == []
    management.login(role, deny=(("grading_scale", str(old), "read"),))
    assert (await client.get(f"/api/v1/grading-scales/{old}")).status_code == 403


@pytest.mark.parametrize("length,expected", [(9, 400), (10, 204), (300, 204), (301, 400), (0, 400)])
async def test_delete_reason_boundaries_after_trim_and_audit(client, management, length, expected):
    """Проверить HTTP-границы после trim и сохранение очищенной причины без изменения при отказе."""
    async with management.sessions() as session:
        grade = await session.scalar(
            select(Grade).where(Grade.student_id == management.prepared.world.students[0])
        )
        identifier = grade.id
        audits = await session.scalar(select(func.count()).select_from(AuditRecord))
    reason = " " * 400 + "x" * length + " " * 400
    response = await client.delete(f"/api/v1/journal/grades/{identifier}", params={"reason": reason})
    assert response.status_code == expected, response.text
    async with management.sessions() as session:
        changed = await session.get(Grade, identifier)
        if expected == 204:
            record = await session.scalar(
                select(AuditRecord).where(
                    AuditRecord.entity_id == identifier, AuditRecord.action == "deleted"
                )
            )
            assert changed.deleted_at is not None and record.after["reason"] == "x" * length
        else:
            assert changed.deleted_at is None and changed.value == "4"
            assert await session.scalar(select(func.count()).select_from(AuditRecord)) == audits


async def test_delete_nul_is_rejected_before_write(client, management):
    """Не сохранять непредставимую причину удаления."""
    async with management.sessions() as session:
        grade = await session.scalar(
            select(Grade).where(Grade.student_id == management.prepared.world.students[0])
        )
    response = await client.delete(
        f"/api/v1/journal/grades/{grade.id}", params={"reason": "Причина\x00удаления"}
    )
    assert response.status_code == 400


@pytest.mark.parametrize("operation", ["patch", "delete", "bulk", "lesson"])
@pytest.mark.parametrize("block", [None, "access", "formed"])
async def test_admin_late_write_keeps_access_state_and_audit(client, management, operation, block):
    """Разрешить admin позднее действие наравне с methodist, сохранив все независимые запреты."""
    async with management.sessions.begin() as session:
        grade = await session.scalar(
            select(Grade).where(Grade.student_id == management.prepared.world.students[0])
        )
        grade.created_at = datetime.now(UTC) - timedelta(days=31)
        lesson = await session.get(Lesson, grade.lesson_id)
        lesson.date = date.today() - timedelta(days=31)
        if operation != "lesson":
            grade.lesson_id = None
        if block == "formed":
            session.add(
                Statement(
                    offering_id=management.offering.id,
                    period_id=management.offering.period_id,
                    version=1,
                    status="formed",
                    rows=[],
                )
            )
        identifier, student, etag = grade.id, grade.student_id, grade_etag(grade.id, grade.updated_at)
    management.login("admin", deny=("write",) if block == "access" else ())
    if operation == "patch":
        response = await client.patch(
            f"/api/v1/journal/grades/{identifier}",
            json={"value": "4", "comment": "Причина изменения"},
            headers={"If-Match": etag},
        )
    elif operation == "delete":
        response = await client.delete(
            f"/api/v1/journal/grades/{identifier}", params={"reason": "Причина удаления"}
        )
    elif operation == "bulk":
        response = await client.post(
            f"/api/v1/journal/offerings/{management.offering.id}/grades:bulk",
            json={
                "items": [
                    {
                        "student_id": str(student),
                        "value": "4",
                        "grade_type": "current",
                        "comment": "Причина изменения",
                    }
                ]
            },
        )
    else:
        from app.services.journal_service import _lesson_response

        response = await client.patch(
            f"/api/v1/journal/lessons/{lesson.id}",
            json={"topic": "Исправлено", "comment": "Причина"},
            headers={"If-Match": _lesson_response(lesson, closed=False).etag},
        )
    assert response.status_code == (403 if block else 204 if operation == "delete" else 200), response.text
    async with management.sessions() as session:
        records = (await session.scalars(select(AuditRecord))).all()
        assert bool(records) is (block is None)


async def test_average_empty_event_mapping_cannot_be_applied_over_current_grades(client, management):
    """Не принять средний вариант без колонок при существующих current оценках."""
    source = management.prepared.source
    source.rows[SETTINGS_SQL][0]["script_hash"] = AVERAGE_SCRIPT
    source.rows[EVENTS_SQL] = []
    async with management.sessions.begin() as session:
        await GradingRuleImporter(session, GradingRuleSource(source)).import_rules(
            management.offering.id, source.guid, {}
        )
    response = await client.post(
        management.path, json={"scale_id": str(management.offering.grading_scale_id)}
    )
    assert response.status_code == 200
    identifier = response.json()["revision_id"]
    assert (await action(client, management, identifier, "submit")).status_code == 200
    management.login("methodist")
    assert (await action(client, management, identifier, "approve")).status_code == 200
    response = await action(client, management, identifier, "apply")
    assert response.status_code == 409 and response.json()["code"] == "grading_data_incompatible"


async def test_low_weighted_rating_does_not_approve_risk_policy(client, management):
    """Не выдавать низкий рейтинг или source isAllowed за согласованное правило риска."""
    async with management.sessions.begin() as session:
        await session.execute(
            update(Grade).where(Grade.student_id == management.prepared.world.students[0]).values(value="0")
        )
    row = (
        await client.get(
            management.prepared.path, params={"student_id": str(management.prepared.world.students[0])}
        )
    ).json()["students"][0]
    assert row["brs_points"] < 3 and row["source_allowed"] is True
    assert row["risk"] is None and row["risk_below_admission"] is None


async def test_previous_active_without_revision_or_descendants_remains_readable_and_not_deletable(
    client, management
):
    """Сохранить исходную активную шкалу при первой миграции, не опираясь на случайные FK-потомки."""
    old = management.offering.grading_scale_id
    response = await client.post(
        "/api/v1/grading-scales", json={"name": "Независимый шаблон", "values": [str(i) for i in range(11)]}
    )
    assert response.status_code == 201
    target = response.json()["id"]
    response = await client.post(management.path, json={"scale_id": target})
    identifier = response.json()["revision_id"]
    body = {
        "answer_weight": 10,
        "attendance_weight": 10,
        "control_action_weight": 30,
        "use_brs_in_session": True,
        "event_weights": {str(management.prepared.source.event_guids[0]): 50},
    }
    assert (await client.patch(management.path, json=body)).status_code == 200
    assert (await action(client, management, identifier, "submit")).status_code == 200
    management.login("methodist")
    assert (await action(client, management, identifier, "approve")).status_code == 200
    assert (await action(client, management, identifier, "apply")).status_code == 200
    async with management.sessions() as session:
        assert (
            await session.scalar(select(Offering.id).where(Offering.grading_scale_id == old).limit(1)) is None
        )
        assert (
            await session.scalar(
                select(OfferingGradingRevision.id).where(OfferingGradingRevision.scale_id == old).limit(1)
            )
            is None
        )
        assert (
            await session.scalar(
                select(GradingScaleVersion.scale_id).where(GradingScaleVersion.family_id == old).limit(1)
            )
            is None
        )
    assert (await client.post(f"/api/v1/grading-scales/{old}/archive")).status_code == 200
    assert (await client.delete(f"/api/v1/grading-scales/{old}")).status_code == 409
    management.login("student")
    response = await client.get(f"/api/v1/grading-scales/{old}")
    assert response.status_code == 200 and response.json()["archived"] is True


@pytest.mark.parametrize(
    "foreign,denied,expected", [(False, False, 200), (True, False, 403), (False, True, 403)]
)
async def test_teacher_assign_requires_own_offering_and_grant(client, management, foreign, denied, expected):
    """Разрешить выбор своей схемы без расширения области или обхода assign."""
    management.login("teacher", identifier=uuid4() if foreign else None, deny=("assign",) if denied else ())
    response = await client.post(
        management.path, json={"scale_id": str(management.offering.grading_scale_id)}
    )
    assert response.status_code == expected, response.text
