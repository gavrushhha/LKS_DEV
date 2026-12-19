"""Заменяемый провайдер СЭД с постоянным локальным stub и явной неготовностью real."""

from typing import Protocol
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import ApiError
from app.core.lks_db import LksSessionDep
from app.models.teacher_docs import DocSedRegistration
from app.schemas.doc_sed import DocSedDocument, DocSedResult, SedProviderName


class SedProvider(Protocol):
    """Граница регистрации документа и получения его состояния в СЭД."""

    @property
    def name(self) -> SedProviderName:
        """Получить код источника без обращения к транспорту."""
        ...

    async def register(self, document: DocSedDocument) -> DocSedResult:
        """Зарегистрировать документ идемпотентно в общей транзакции вызывающего сервиса."""
        ...

    async def status(self, doc_id: UUID) -> DocSedResult:
        """Получить состояние регистрации по внутренней связи с документом."""
        ...


class StubSedProvider:
    """Локальная СЭД с сохранением идентификатора, снимка и статуса в PostgreSQL."""

    name: SedProviderName = "stub"

    def __init__(self, session: AsyncSession) -> None:
        """Принять общую сессию без отдельного commit или собственного пула."""
        self.session = session

    async def register(self, document: DocSedDocument) -> DocSedResult:
        """Сохранить первую регистрацию и вернуть прежнюю при повторе."""
        record = await self.session.get(DocSedRegistration, (document.doc_id, self.name))
        if record is None:
            record = DocSedRegistration(
                doc_id=document.doc_id,
                provider=self.name,
                external_id=f"stub-{uuid5(NAMESPACE_URL, f'urn:lks:sed:stub:{document.doc_id}')}",
                status="registered",
                payload=document.model_dump(mode="json"),
            )
            self.session.add(record)
            await self.session.flush()
        return DocSedResult.model_validate(record)

    async def status(self, doc_id: UUID) -> DocSedResult:
        """Прочитать сохранённое состояние независимо от времени жизни Python-процесса."""
        record = await self.session.get(DocSedRegistration, (doc_id, self.name), populate_existing=True)
        if record is None:
            raise ApiError(404, "sed_registration_not_found", "Документ ещё не зарегистрирован в СЭД")
        return DocSedResult.model_validate(record)


class RealSedProvider:
    """Явно отключённый транспорт СЭД до согласования внешнего контракта."""

    name: SedProviderName = "real"

    async def register(self, document: DocSedDocument) -> DocSedResult:
        """Отклонить регистрацию без сетевого вызова или подмены локальным успехом."""
        raise ApiError(501, "sed_not_implemented", "Подключение СЭД ещё не реализовано")

    async def status(self, doc_id: UUID) -> DocSedResult:
        """Отклонить чтение без обращения к сети и к данным stub-провайдера."""
        raise ApiError(501, "sed_not_implemented", "Подключение СЭД ещё не реализовано")


def get_sed_provider(session: LksSessionDep) -> SedProvider:
    """Выбрать провайдер конфигурацией без неявного fallback между режимами."""
    return StubSedProvider(session) if settings.sed_provider == "stub" else RealSedProvider()
