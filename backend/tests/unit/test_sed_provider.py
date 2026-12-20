"""Проверки выбора провайдера и явной неготовности боевого транспорта СЭД."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.core.config import Settings, settings
from app.core.errors import ApiError
from app.integrations.sed import RealSedProvider, StubSedProvider, get_sed_provider
from app.schemas.doc_sed import DocSedDocument


@pytest.mark.parametrize("mode,expected", [("stub", StubSedProvider), ("real", RealSedProvider)])
def test_provider_flag_selects_exact_implementation(monkeypatch, mode, expected):
    """Выбрать только явно заданную реализацию через общую зависимость."""
    monkeypatch.setattr(settings, "sed_provider", mode)
    assert isinstance(get_sed_provider(AsyncMock()), expected)


@pytest.mark.parametrize("mode", ["", "disabled", "REAL", "unknown"])
def test_unknown_provider_is_configuration_error(mode):
    """Не подменять неизвестный режим успешной локальной регистрацией."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, sed_provider=mode)


@pytest.mark.parametrize("operation", ["register", "status"])
async def test_real_provider_always_returns_domain_501(operation):
    """Отказать без настройки адреса или сетевого клиента боевой СЭД."""
    provider = RealSedProvider()
    document = DocSedDocument(
        doc_id=uuid4(), owner_teacher_id=uuid4(), type="outgoing", title="Документ", attachments=[]
    )
    with pytest.raises(ApiError) as error:
        if operation == "register":
            await provider.register(document)
        else:
            await provider.status(document.doc_id)
    assert error.value.status_code == 501 and error.value.code == "sed_not_implemented"
