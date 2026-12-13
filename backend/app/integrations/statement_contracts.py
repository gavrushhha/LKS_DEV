"""Заменяемые зависимости ведомостей без неутверждённых предметных правил."""

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import User
from app.core.errors import ApiError
from app.schemas.statements import (
    SourceStatement,
    StatementAction,
    StatementMutation,
    StatementRevisionAction,
    StatementRevisionRequest,
)


class StatementSource(Protocol):
    """Чтение проверенного представления мастер-системы."""

    async def get(self, source_guid: UUID, *, session: AsyncSession) -> SourceStatement:
        """Получить ведомость с подтверждёнными связями и версией."""
        ...


@dataclass(frozen=True)
class StatementDecision:
    """Результат согласованного предметного перехода."""

    snapshot: SourceStatement
    event_type: str | None = None


class StatementPolicy(Protocol):
    """Согласованные поля, переходы и зоны ответственности."""

    async def apply(
        self, user: User, current: SourceStatement, action: StatementAction, data: StatementMutation
    ) -> StatementDecision:
        """Проверить состояние и построить разрешённое изменение."""
        ...

    async def revise(
        self,
        user: User,
        current: SourceStatement,
        action: StatementRevisionAction,
        data: StatementRevisionRequest,
    ) -> StatementDecision:
        """Вернуть или аннулировать редакцию по подтверждённому полномочию УО."""
        ...


class UnconfiguredStatementPolicy:
    """Явная граница открытых решений о состояниях и полях."""

    async def apply(
        self, user: User, current: SourceStatement, action: StatementAction, data: StatementMutation
    ) -> StatementDecision:
        """Сообщить о несогласованном контракте без подмены запретом роли."""
        raise ApiError(503, "statement_policy_unavailable", "Правила переходов ведомости не согласованы")

    async def revise(
        self,
        user: User,
        current: SourceStatement,
        action: StatementRevisionAction,
        data: StatementRevisionRequest,
    ) -> StatementDecision:
        """Сообщить о неподключённой политике без обхода прав."""
        raise ApiError(503, "statement_policy_unavailable", "Политика ведомостей не подключена")


class StatementRating(Protocol):
    """Применимый расчёт рейтинга и итогов из общей реализации БРС."""

    async def refresh(self, current: SourceStatement, *, session: AsyncSession) -> SourceStatement:
        """Явно обновить рейтинг по правилам мастер-системы."""
        ...


class UnconfiguredStatementRating:
    """Недоступный общий расчёт без фиктивной формулы."""

    async def refresh(self, current: SourceStatement, *, session: AsyncSession) -> SourceStatement:
        """Сообщить о неподключённом расчёте БРС."""
        raise ApiError(503, "statement_rating_unavailable", "Расчёт рейтинга ведомости не подключён")


class StatementFiles(Protocol):
    """Хранилище files/S3 за независимой от рендера границей."""

    async def put(self, key: str, content: bytes, media_type: str) -> None:
        """Сохранить файл по устойчивому ключу без публичной ссылки."""
        ...

    async def get(self, key: str) -> bytes:
        """Прочитать сохранённый объект по внутреннему ключу."""
        ...


class TransientStatementFiles:
    """Временный режим бинарной выдачи без постоянного хранилища."""

    async def put(self, key: str, content: bytes, media_type: str) -> None:
        """Оставить постоянное хранение отключённым до подключения files/S3."""
        return None

    async def get(self, key: str) -> bytes:
        """Не выдавать фиктивное содержимое из временного адаптера."""
        raise ApiError(503, "statement_files_unavailable", "Временное хранилище не сохраняет файлы")


class UnconfiguredStatementFiles:
    """Недоступное постоянное хранилище без ложного подтверждения сохранения."""

    async def put(self, key: str, content: bytes, media_type: str) -> None:
        """Отказать в выдаче, если обязательное хранение не подключено."""
        raise ApiError(503, "statement_files_unavailable", "Постоянное хранилище ведомостей не настроено")

    async def get(self, key: str) -> bytes:
        """Отказать в чтении из ненастроенного хранилища."""
        raise ApiError(503, "statement_files_unavailable", "Хранилище ведомостей не настроено")
