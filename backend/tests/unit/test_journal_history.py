"""Права, непрозрачные курсоры и нормализация публичной истории."""

from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.core.deps import User
from app.core.errors import ApiError
from app.models.journal import AuditRecord
from app.schemas.journal_history import HistoryFilters
from app.services.journal_access import JournalResource
from app.services.journal_history import JournalHistoryService


def history_service():
    """Подготовить сервис с контролируемыми границами авторизации и SQL."""
    user = User(str(uuid4()), "teacher", ("teacher",))
    offering = uuid4()
    access = MagicMock(require=AsyncMock(return_value=JournalResource(offering, user.id, "101")))
    repository = MagicMock(page=AsyncMock(return_value=[]))
    return JournalHistoryService(repository, access), repository, access, user, offering


@pytest.mark.parametrize("roles", [("student",), ("parent",), ("guest",), ()])
async def test_history_forbids_roles_before_resource_lookup(roles):
    """Не раскрывать историю и существование дисциплины неподходящим ролям."""
    service, repository, access, user, offering = history_service()
    user = User(user.id, "reader", roles, schedule_group_ids=("101",))
    with pytest.raises(ApiError) as error:
        await service.read(user, offering, HistoryFilters())
    assert error.value.status_code == 403
    access.require.assert_not_awaited()
    repository.page.assert_not_awaited()


@pytest.mark.parametrize(
    "action,expected",
    [
        ("create", "create"),
        ("created", "create"),
        ("updated", "update"),
        ("update", "update"),
        ("delete", "delete"),
        ("deleted", "delete"),
    ],
)
async def test_legacy_actions_keep_actor_and_before_after(action, expected):
    """Привести старые действия к контракту без изменения самих записей."""
    service, repository, _, user, offering = history_service()
    record = AuditRecord(
        id=uuid4(),
        entity="grade",
        entity_id=uuid4(),
        action=action,
        actor_id=uuid4(),
        before={"value": "4"},
        after={"value": "5"},
        created_at=datetime(2026, 12, 8),
    )
    repository.page.return_value = [record]
    page = await service.read(user, offering, HistoryFilters())
    assert page.items[0].action == expected and record.action == action
    assert page.items[0].before == record.before and page.items[0].after == record.after
    assert page.items[0].actor.id == str(record.actor_id)
    assert page.items[0].created_at.tzinfo == UTC


async def test_cursor_binds_position_to_offering_and_filters():
    """Продолжить страницу с другим размером и отклонить курсор другого запроса."""
    service, repository, _, user, offering = history_service()
    when = datetime(2026, 12, 8, tzinfo=UTC)
    records = [
        AuditRecord(
            id=uuid4(),
            entity="grade",
            entity_id=uuid4(),
            action="created",
            actor_id=uuid4(),
            before=None,
            after={},
            created_at=when,
        )
        for _ in range(2)
    ]
    repository.page.return_value = records
    page = await service.read(user, offering, HistoryFilters(limit=1, entity="grade"))
    assert len(page.items) == 1 and page.next_cursor
    await service.read(user, offering, HistoryFilters(limit=2, entity="grade", cursor=page.next_cursor))
    assert repository.page.await_args.kwargs["position"] == (when, records[0].id)
    for other, filters in [
        (uuid4(), HistoryFilters(entity="grade", cursor=page.next_cursor)),
        (offering, HistoryFilters(entity="attendance", cursor=page.next_cursor)),
    ]:
        repository.page.reset_mock()
        with pytest.raises(ApiError) as error:
            await service.read(user, other, filters)
        assert error.value.code == "invalid_cursor"
        repository.page.assert_not_awaited()


@pytest.mark.parametrize("cursor", ["!", "not-json", "====", "e30", "тест"])
async def test_bad_cursor_is_problem_without_history_query(cursor):
    """Не выполнять выборку истории при повреждённом курсоре."""
    service, repository, _, user, offering = history_service()
    with pytest.raises(ApiError) as error:
        await service.read(user, offering, HistoryFilters(cursor=cursor))
    assert error.value.code == "invalid_cursor"
    repository.page.assert_not_awaited()


async def test_period_and_mixed_role_context():
    """Исключить студенческую роль из прав истории и проверить порядок дат."""
    service, repository, access, user, offering = history_service()
    mixed = User(user.id, "mixed", ("teacher", "student"), schedule_group_ids=("101",))
    with pytest.raises(ApiError) as error:
        await service.read(
            mixed, offering, HistoryFilters(date_from=date(2026, 12, 8), date_to=date(2026, 12, 7))
        )
    assert error.value.code == "invalid_period"
    assert access.require.await_args.args[0].roles == ("teacher",)
    repository.page.assert_not_awaited()


async def test_unknown_saved_action_reports_unavailable_history():
    """Не подменять повреждённое действие вымышленным значением публичного контракта."""
    service, repository, _, user, offering = history_service()
    repository.page.return_value = [
        AuditRecord(
            id=uuid4(),
            entity="grade",
            entity_id=uuid4(),
            action="unknown",
            actor_id=uuid4(),
            before=None,
            after={},
            created_at=datetime.now(UTC),
        )
    ]
    with pytest.raises(ApiError) as error:
        await service.read(user, offering, HistoryFilters())
    assert error.value.status_code == 503 and error.value.code == "history_unavailable"
