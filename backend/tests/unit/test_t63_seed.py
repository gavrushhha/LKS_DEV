"""Проверки ограничений и идентификаторов тестового журнала T6.3."""

import pytest

from scripts.seed_t63_journal import _IDS, LESSON_IDS, STUDENT_IDS, fixture_id, validate_seed_dsn


def test_fixture_ids_are_stable_and_unique():
    """Каждый тестовый студент и каждое занятие имеют постоянный ID."""
    assert len(set(STUDENT_IDS)) == 20
    assert len(set(LESSON_IDS)) == 10
    assert STUDENT_IDS[0] == fixture_id("student/1")
    assert all(fixture_id(name).version == 4 for name in _IDS)


@pytest.mark.parametrize(
    ("dsn", "environment"),
    [
        ("postgresql+asyncpg://user:pass@localhost/unisirius", "dev"),
        ("postgresql+asyncpg://user:pass@remote/lks_test", "dev"),
        ("postgresql+asyncpg://user:pass@localhost/lks", "dev"),
        ("postgresql+asyncpg://user:pass@localhost/lks_test", "stage"),
    ],
)
def test_seed_rejects_nonlocal_or_non_test_database(dsn, environment):
    """Скрипт не должен заполнять источник или окружения stage/prod."""
    with pytest.raises(ValueError):
        validate_seed_dsn(dsn, environment)


def test_seed_accepts_local_dev_database():
    dsn = "postgresql+asyncpg://user:pass@localhost/lks_dev"
    assert validate_seed_dsn(dsn, "dev") == dsn
