"""Выборка активных сеток звонков и валидация каталога."""

import sqlite3
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core.config import settings
from app.models.schedule_snapshot import BellCatalog
from app.services.bell_sync import build_catalog, sync_bells
from app.source.tandem.queries import BELL_SCHEDULES

PAIR = {"id": 20, "title_p": "Общая", "schedule_id": 20, "number_p": 1, "starttime_p": 525, "endtime_p": 605}


def test_active_catalog(monkeypatch):
    """Проверить реальный SELECT на справочнике без таблицы занятий."""
    titles = ["Общее 25/26 год", "Корпус Спорт", "Корпус Спорт СПО", "Разговоры о важном"]
    monkeypatch.setattr(settings, "bell_schedule_public_titles", frozenset(titles))
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE sc_bell (id INTEGER PRIMARY KEY, title_p TEXT, active_p BOOLEAN);
        CREATE TABLE sc_bell_entry (schedule_id INTEGER, number_p INTEGER,
            starttime_p INTEGER, endtime_p INTEGER);
        INSERT INTO sc_bell VALUES (1, 'Общее 25/26 год', TRUE), (2, 'Корпус Спорт', TRUE),
            (11, 'Корпус Спорт СПО', TRUE), (12, 'Разговоры о важном', TRUE), (13, 'ВО', FALSE);
        INSERT INTO sc_bell_entry VALUES (1, 3, 650, 730), (1, 1, 525, 605), (1, 1, 525, 605),
            (2, 1, 510, 590), (11, 1, 480, 560), (12, 1, 480, 510), (13, 1, 540, 635);
    """)

    def read():
        return build_catalog([dict(row) for row in db.execute(BELL_SCHEDULES)])

    grids = read()
    assert [g.id for g in grids] == ["1", "2", "11", "12"]
    assert [g.name for g in grids] == titles
    assert [p.number for p in grids[0].pairs] == [1, 3]
    assert [(g.pairs[0].starts_at, g.pairs[0].ends_at) for g in grids] == [
        ("08:45", "10:05"),
        ("08:30", "09:50"),
        ("08:00", "09:20"),
        ("08:00", "08:30"),
    ]
    db.execute("UPDATE sc_bell SET title_p = 'Недоступное название' WHERE id = 1")
    db.execute("UPDATE sc_bell SET active_p = FALSE WHERE id = 2")
    db.execute("INSERT INTO sc_bell VALUES (14, NULL, TRUE)")
    changed = read()
    assert [g.id for g in changed] == ["1", "11", "12", "14"]
    assert changed[0].name == "Сетка 1" and changed[0].pairs == grids[0].pairs
    assert changed[-1].pairs == []
    db.execute("UPDATE sc_bell SET active_p = FALSE")
    assert read() == []
    db.close()


def test_same_name_and_time_are_separate(monkeypatch):
    """Сохранить две сетки с полностью совпадающими данными."""
    monkeypatch.setattr(settings, "bell_schedule_public_titles", frozenset({"Общая"}))
    grids = build_catalog([PAIR, PAIR | {"id": 9, "schedule_id": 9}])
    assert [g.id for g in grids] == ["9", "20"]
    assert grids[0].name == grids[1].name == "Общая"
    assert grids[0].pairs == grids[1].pairs


@pytest.mark.parametrize(
    "delta",
    [
        {"number_p": None},
        {"number_p": 0},
        {"number_p": 11},
        {"number_p": True},
        {"starttime_p": None},
        {"endtime_p": None},
        {"starttime_p": -1},
        {"endtime_p": 525},
        {"endtime_p": 1440},
        {"endtime_p": 604},
    ],
)
def test_reject_invalid_or_conflicting_pair(delta):
    """Не пропускать ошибочную запись даже при наличии другой корректной пары."""
    with pytest.raises(ValueError, match="сетк"):
        build_catalog([PAIR, PAIR | delta])


@pytest.mark.parametrize("failure", ["connection", "data", "redis"])
async def test_sync_failure_preserves_publication(failure):
    """Отмечать сбой без потери времени последней публикации и проверенных пар."""
    published = datetime.now(UTC)
    schedules = [build_catalog([PAIR])[0].model_dump()]
    row = BellCatalog(id=1, revision=uuid4(), published_at=published, failed=False, schedules=schedules)
    sessions = MagicMock()
    db = sessions.return_value.__aenter__.return_value
    db.begin = MagicMock()
    db.get_one = AsyncMock(return_value=row)
    source, cache = AsyncMock(), AsyncMock()
    source.fetch.return_value = []
    if failure == "connection":
        source.connect.side_effect = ConnectionError()
    elif failure == "data":
        source.fetch.return_value = [PAIR, PAIR | {"number_p": 11}]
    else:
        cache.invalidate.side_effect = RedisConnectionError()
    with pytest.raises((ValueError, RedisConnectionError, ConnectionError)):
        await sync_bells(source, sessions, cache)
    assert row.failed and row.published_at == published and row.schedules == schedules
    assert cache.save.await_args.args[0].is_stale
    if failure != "redis":
        cache.invalidate.assert_not_awaited()
