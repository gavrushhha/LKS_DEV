"""Проверки явных групповых назначений адресатов без расширения области."""

import json
from pathlib import Path
from uuid import uuid4

import pytest
import yaml

from app.core.errors import ApiError
from app.integrations.sick_leave_recipients import ConfiguredSickLeaveRecipients


async def test_actual_config_file_deduplicates_roles_and_isolates_groups(tmp_path):
    """Прочитать файл с назначениями и вернуть только адресатов нужной группы."""
    curator, dean, other = uuid4(), uuid4(), uuid4()
    path = tmp_path / "recipients.json"
    path.write_text(
        json.dumps(
            {
                "groups": {
                    "101": {"curator_ids": [str(curator)], "deanery_ids": [str(dean), str(curator)]},
                    "202": {"curator_ids": [str(other)], "deanery_ids": []},
                    "303": {"curator_ids": [], "deanery_ids": []},
                }
            }
        ),
        encoding="utf-8-sig",
    )
    source = ConfiguredSickLeaveRecipients.from_file(str(path))
    assert await source.for_group("101") == {curator, dean}
    assert await source.for_group("303") == set()
    with pytest.raises(ApiError) as error:
        await source.for_group("404")
    assert error.value.code == "sick_leave_group_unconfigured"
    assert await source.groups_for(curator, ("curator",)) == {"101"}
    assert await source.groups_for(dean, ("deanery",)) == {"101"}
    assert await source.groups_for(curator, ("admin",)) == set()
    assert await source.groups_for(dean, ("curator",)) == set()


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"groups": {}},
        {"groups": {" ": {"curator_ids": [], "deanery_ids": []}}},
        {"groups": {"101": {"curator_ids": ["not-a-uuid"], "deanery_ids": []}}},
        {"groups": {"101": {"curator_ids": []}}},
        {"groups": {"101": {"curator_ids": [], "deanery_ids": [], "admin": True}}},
        {"groups": {" 101": {"curator_ids": [], "deanery_ids": []}}},
    ],
)
def test_invalid_config_fails_closed_without_exposing_contents(tmp_path, data):
    """Не превращать ошибку или пропущенное назначение в подтверждённый пустой список."""
    path = tmp_path / "recipients.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ApiError) as error:
        ConfiguredSickLeaveRecipients.from_file(str(path))
    assert error.value.status_code == 503
    assert "not-a-uuid" not in str(error.value)


@pytest.mark.parametrize("path", ["", "missing-recipients-file.json"])
def test_missing_configuration_is_unavailable(path):
    """Требовать явно настроенный источник адресатов."""
    with pytest.raises(ApiError) as error:
        ConfiguredSickLeaveRecipients.from_file(path)
    assert error.value.status_code == 503


def test_compose_shares_read_only_directory_with_api_and_worker():
    """Подключить общий файл назначений к API и обработчику только на чтение."""
    compose = Path(__file__).resolve().parents[3] / "docker-compose.yml"
    services = yaml.safe_load(compose.read_text(encoding="utf-8"))["services"]
    for name in ("api", "sick-leave-notifications"):
        service = services[name]
        assert service["environment"]["SICK_LEAVE_RECIPIENT_BINDINGS_FILE"] == "/bindings/recipients.json"
        assert (
            "${SICK_LEAVE_RECIPIENT_BINDINGS_HOST_DIR:-./secrets/sick-leave}:/bindings:ro"
            in service["volumes"]
        )
