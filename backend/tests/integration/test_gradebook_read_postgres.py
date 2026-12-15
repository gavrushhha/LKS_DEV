"""HTTP-чтение зачётки на PostgreSQL с доверенными identity/access."""

from datetime import UTC, date, datetime
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_gradebook_storage_postgres import migrated_gradebook as migrated_gradebook

from app.integrations.access import AccessClient
from app.integrations.access_stub import StubAccessProvider, StubGrant, StubPolicy, StubPrincipal
from app.main import app
from app.models.gradebook import GradebookEntry, TranscriptSnapshot
from app.models.journal import JournalStudent, Offering
from app.models.schedule_dictionary import ScheduleGroup
from app.repositories.gradebook_repository import GradebookRepository

pytestmark = pytest.mark.integration


def _headers(role: str, **extra: str) -> dict[str, str]:
    return {"Authorization": f"Bearer gradebook-test-{role}", **extra}


@pytest.fixture
async def gradebook(migrated_gradebook):
    """Заполнить разные области студентов и подключить существующие точки DI."""
    engine = create_async_engine(migrated_gradebook)
    student, other, teacher, second_teacher = (uuid4() for _ in range(4))
    own_group, other_group = (str(uuid4().int % 10**18) for _ in range(2))
    offering, second_offering, discipline, other_discipline = (uuid4() for _ in range(4))
    period, statement_guid = uuid4(), uuid4()
    principals = {
        "student": StubPrincipal(id=student, login="student", roles=("student",)),
        "other": StubPrincipal(id=other, login="other", roles=("student",)),
        "parent": StubPrincipal(id=uuid4(), login="parent", roles=("parent",), child_ids=(student,)),
        "curator": StubPrincipal(id=uuid4(), login="curator", roles=("curator",), group_ids=(own_group,)),
        "teacher": StubPrincipal(id=teacher, login="teacher", roles=("teacher",)),
        "methodist": StubPrincipal(
            id=uuid4(),
            login="methodist",
            roles=("methodist",),
            managed_group_ids=(other_group,),
            gradebook_group_ids=(own_group,),
        ),
        "offering-office": StubPrincipal(
            id=uuid4(), login="offering-office", roles=("methodist",), gradebook_offering_ids=(offering,)
        ),
        "unassigned": StubPrincipal(
            id=uuid4(),
            login="unassigned",
            roles=("methodist",),
            group_ids=(own_group,),
            managed_group_ids=(own_group,),
        ),
        "admin": StubPrincipal(id=uuid4(), login="admin", roles=("admin",)),
    }

    def install_access(exclude: str = "") -> None:
        stub = StubAccessProvider(
            StubPolicy(
                principals=tuple(principals.values()),
                token_hashes={
                    sha256(f"gradebook-test-{role}".encode()).hexdigest(): principal.id
                    for role, principal in principals.items()
                },
                grants=tuple(
                    StubGrant(user_id=user.id, resource="gradebook", resource_id="*", actions=("read",))
                    for role, user in principals.items()
                    if role != exclude
                ),
            )
        )
        app.state.access_stub = stub
        app.state.access_client = AccessClient(stub)

    try:
        async with engine.connect() as connection, connection.begin() as transaction:
            sessions = async_sessionmaker(
                connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
            )
            async with sessions.begin() as session:
                session.add_all(
                    [
                        ScheduleGroup(source_id=own_group, title="Группа A"),
                        ScheduleGroup(source_id=other_group, title="Группа B"),
                        JournalStudent(id=student, name="Студент A", group_id=own_group),
                        JournalStudent(id=other, name="Студент B", group_id=other_group),
                    ]
                )
                await session.flush()
                session.add_all(
                    [
                        Offering(
                            id=offering,
                            curriculum_unit_id=discipline,
                            period_id=period,
                            teacher_id=teacher,
                            group_id=own_group,
                        ),
                        Offering(
                            id=second_offering,
                            curriculum_unit_id=other_discipline,
                            period_id=uuid4(),
                            teacher_id=second_teacher,
                            group_id=own_group,
                        ),
                    ]
                )
                await session.flush()
                repo = GradebookRepository(session)
                now = datetime.now(UTC)
                base = {
                    "student_id": student,
                    "source": "tandem",
                    "observed_at": now,
                    "semester": 1,
                    "course": 1,
                    "discipline_id": str(discipline),
                    "discipline_name": "Алгебра",
                    "plan_attestation_id": "exam",
                    "control_form": "Экзамен",
                    "hours": "72.00",
                    "credits": "2.00",
                    "teachers": ["Преподаватель А"],
                }
                for uid, book_number in ((student, "А-001"), (other, "Б-002")):
                    await repo.import_projection(
                        TranscriptSnapshot(
                            student_id=uid,
                            source="tandem",
                            external_id=str(uid),
                            observed_at=now,
                            book_number=book_number,
                        )
                    )
                entry_id = await repo.import_projection(
                    GradebookEntry(
                        **base,
                        external_id="algebra",
                        offering_id=offering,
                        publication_state="published",
                        result_value="5",
                        result_positive=True,
                        result_date=date(2026, 12, 12),
                        source_result_id="result1",
                        source_statement_id=str(statement_guid),
                        source_statement_closed_at=now,
                    )
                )
                await repo.import_projection(
                    GradebookEntry(
                        **{**base, "discipline_id": str(other_discipline), "discipline_name": "Физика"},
                        external_id="physics",
                        offering_id=second_offering,
                        publication_state="correcting",
                    )
                )
            install_access()
            app.state.db_sessions = sessions
            yield SimpleNamespace(
                root=f"/api/v1/gradebook/{student}/semesters",
                other=f"/api/v1/gradebook/{other}/semesters",
                student=student,
                teacher=teacher,
                group=own_group,
                offering=offering,
                second_offering=second_offering,
                period=period,
                statement_guid=statement_guid,
                now=now,
                entry_fields=base,
                discipline=discipline,
                other_discipline=other_discipline,
                entry_id=entry_id,
                sessions=sessions,
                install_access=install_access,
            )
            await transaction.rollback()
    finally:
        await engine.dispose()


@pytest.mark.parametrize("role", ["student", "parent", "teacher", "curator", "methodist", "admin"])
async def test_read_respects_student_and_offering_scope(client, gradebook, role):
    """Проверить шесть ролей на данных из одной БД."""
    headers = _headers(role)
    semesters = await client.get(gradebook.root, headers=headers)
    assert semesters.status_code == 200 and semesters.json()["semesters"] == [{"course": 1, "semester": 1}]
    assert semesters.json()["book_number"] == (None if role == "teacher" else "А-001")
    semester = await client.get(f"{gradebook.root}/1", headers=headers)
    assert semester.status_code == 200
    expected_names = {"Алгебра"} if role == "teacher" else {"Алгебра", "Физика"}
    assert {row["discipline_name"] for row in semester.json()["assessments"]} == expected_names

    path = f"{gradebook.root}/1/disciplines/{gradebook.discipline}"
    detail = await client.get(path, headers=headers)
    assert detail.status_code == 200
    item = detail.json()["assessments"][0]
    assert item["publication_state"] == "published" and item["status_label"] is None
    assert item["result"] == {"value": "5", "positive": True, "date": "2026-12-12"}
    assert (item["hours"], item["credits"], item["teachers"]) == ("72.00", "2.00", ["Преподаватель А"])
    assert not {"source_result_id", "source_statement_id"} & set(item)

    other_result = await client.get(gradebook.other, headers=_headers(role, **{"If-None-Match": "*"}))
    assert other_result.status_code == (304 if role == "admin" else 403)
    hidden = await client.get(f"{gradebook.root}/1/disciplines/{gradebook.other_discipline}", headers=headers)
    if role == "teacher":
        assert hidden.status_code == 404
    else:
        assert hidden.status_code == 200
        correction = hidden.json()["assessments"][0]
        assert correction["result"] is None and correction["status_label"] == "На исправлении"


async def test_etag_validates_each_get_after_auth_and_updates(client, gradebook):
    """Сверить 304, отзыв доступа и видимое изменение оценки."""
    paths = (gradebook.root, f"{gradebook.root}/1", f"{gradebook.root}/1/disciplines/{gradebook.discipline}")
    for path in paths:
        assert (await client.get(path)).status_code == 401
        response = await client.get(path, headers=_headers("student"))
        tag = response.headers["etag"]
        repeat = await client.get(
            path, headers=_headers("student", **{"If-None-Match": tag.removeprefix("W/")})
        )
        assert repeat.status_code == 304 and not repeat.content
        assert repeat.headers["etag"] == tag
        assert repeat.headers["cache-control"] == "private, no-cache"
        assert repeat.headers["vary"] == "Authorization"
        denied = await client.get(path, headers=_headers("other", **{"If-None-Match": tag}))
        assert denied.status_code == 403 and "etag" not in denied.headers
        assert denied.json()["trace_id"] == denied.headers["x-request-id"]

    before = await client.get(paths[-1], headers=_headers("student"))
    async with gradebook.sessions.begin() as session:
        await session.execute(
            update(GradebookEntry)
            .where(GradebookEntry.id == gradebook.entry_id)
            .values(publication_state="correcting", result_value=None, result_positive=None, result_date=None)
        )
    after = await client.get(
        paths[-1], headers=_headers("student", **{"If-None-Match": before.headers["etag"]})
    )
    assert after.status_code == 200 and after.headers["etag"] != before.headers["etag"]
    assert after.json()["assessments"][0]["result"] is None
    gradebook.install_access(exclude="student")
    revoked = await client.get(
        paths[-1], headers=_headers("student", **{"If-None-Match": after.headers["etag"]})
    )
    assert revoked.status_code == 403 and "etag" not in revoked.headers


async def test_unknown_resource_and_missing_permissions(client, gradebook):
    """Отличить неизвестный доступный ресурс от чужого и неверного идентификатора."""
    assert (await client.get(gradebook.root, headers=_headers("unassigned"))).status_code == 403
    assert (await client.get(f"{gradebook.root}/99", headers=_headers("student"))).status_code == 404
    assert (
        await client.get(f"{gradebook.root}/1/disciplines/{uuid4()}", headers=_headers("student"))
    ).status_code == 404
    malformed = await client.get(f"{gradebook.root}/0", headers=_headers("student"))
    assert malformed.status_code == 400
    assert malformed.headers["content-type"] == "application/problem+json"
    assert malformed.json()["trace_id"]
    empty = await client.get(gradebook.other, headers=_headers("other"))
    assert empty.status_code == 200 and empty.json()["semesters"] == []


async def test_methodist_uses_only_the_assigned_gradebook_scope(client, gradebook):
    """Различить назначение учёта группы, дисциплины и отдельную зону БРС."""
    program = gradebook.root.removesuffix("/semesters") + "/progress"
    assert (await client.get(gradebook.other, headers=_headers("methodist"))).status_code == 403
    assert (await client.get(gradebook.root, headers=_headers("unassigned"))).status_code == 403
    assert (await client.get(program, headers=_headers("unassigned"))).status_code == 403

    group = await client.get(f"{gradebook.root}/1", headers=_headers("methodist"))
    assert group.status_code == 200 and group.json()["book_number"] == "А-001"
    assert len(group.json()["assessments"]) == 2
    assert (await client.get(program, headers=_headers("methodist"))).status_code == 200

    headers = _headers("offering-office")
    offering = await client.get(f"{gradebook.root}/1", headers=headers)
    assert offering.status_code == 200 and offering.json()["book_number"] is None
    assert [row["id"] for row in offering.json()["assessments"]] == [str(gradebook.entry_id)]
    assert (await client.get(program, headers=headers)).status_code == 403
    assert (await client.get(f"{program}/offerings/{gradebook.offering}", headers=headers)).status_code == 200
    assert (
        await client.get(f"{program}/offerings/{gradebook.second_offering}", headers=headers)
    ).status_code == 404
    gradebook.install_access(exclude="offering-office")
    assert (await client.get(gradebook.root, headers=headers)).status_code == 403
