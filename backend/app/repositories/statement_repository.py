"""Транзакционное хранение проекций ведомостей и их событий."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.models.journal import AuditRecord, Offering, Statement
from app.models.statement_support import StatementEvent
from app.schemas.statements import SourceStatement, StatementResponse


def statement_snapshot(record: Statement) -> StatementResponse:
    """Получить типизированную карточку без выдуманной идентичности старых строк."""
    if not all((record.source_guid, record.kind, record.source_status, record.imported_at)):
        raise ApiError(503, "statement_mapping_unavailable", "Ведомость ещё не связана с источником")
    return StatementResponse.model_validate(
        {
            "id": record.id,
            "source_guid": record.source_guid,
            "offering_id": record.offering_id,
            "period_id": record.period_id,
            "kind": record.kind,
            "source_status": record.source_status,
            "version": record.version,
            "number": record.number,
            "discipline": record.discipline,
            "period": record.period,
            "rows": record.rows,
            "formed_at": record.formed_at,
            "fixed_at": record.fixed_at,
            "signed_at": record.signed_at,
            "signed_by": record.signed_by,
            "signature_stub": record.signature_stub,
            "closed_at": record.closed_at,
            "template_id": record.template_id,
            "imported_at": record.imported_at,
        }
    )


class StatementRepository:
    """Репозиторий в общей сессии БД ЛКС."""

    def __init__(self, session: AsyncSession) -> None:
        """Принять сессию из общего пула приложения."""
        self.session = session

    async def offering(self, offering_id: UUID, *, lock: bool = False) -> Offering:
        """Получить дисциплину с общей блокировкой всех писателей журнала."""
        query = select(Offering).where(Offering.id == offering_id)
        if lock:
            query = query.with_for_update().execution_options(populate_existing=True)
        record = await self.session.scalar(query)
        if record is None:
            raise ApiError(404, "offering_not_found", "Дисциплина не найдена")
        return record

    async def get(self, statement_id: UUID) -> Statement:
        """Получить сохранённую ведомость по локальному идентификатору."""
        record = await self.session.get(Statement, statement_id, populate_existing=True)
        if record is None:
            raise ApiError(404, "statement_not_found", "Ведомость не найдена")
        return record

    async def candidates(self, source_status: str | None) -> list[Statement]:
        """Прочитать кандидатов до серверной проверки области и пагинации."""
        query = select(Statement).where(Statement.source_guid.is_not(None))
        if source_status is not None:
            query = query.where(Statement.source_status == source_status)
        return list(await self.session.scalars(query.order_by(Statement.id)))

    async def save(
        self, snapshot: SourceStatement, actor: UUID, *, imported: bool, event_type: str | None = None
    ) -> Statement:
        """Сохранить представление, аудит и предметное событие одной транзакцией."""
        if imported and self.session.bind is not None and self.session.bind.dialect.name == "postgresql":
            # Настройка действует только внутри текущей транзакции импорта.
            await self.session.execute(text("SET LOCAL lks.tandem_capture = 'off'"))
        record = await self.session.scalar(
            select(Statement).where(Statement.source_guid == snapshot.source_guid).with_for_update()
        )
        before = statement_snapshot(record).model_dump(mode="json") if record else None
        if record is not None:
            if record.offering_id != snapshot.offering_id or record.period_id != snapshot.period_id:
                raise ApiError(
                    409, "statement_identity_conflict", "Источник изменил принадлежность ведомости"
                )
            if record.version > snapshot.version:
                raise ApiError(409, "statement_revision_conflict", "Получена устаревшая версия ведомости")
            if (record.closed_at is not None or record.status == "closed") and (
                snapshot.closed_at is None and snapshot.source_status != "closed"
            ):
                raise ApiError(409, "statement_reopen_unavailable", "Повторное открытие не согласовано")
        else:
            record = Statement(id=uuid4(), pdf_file_id=None)
            self.session.add(record)
        for key, value in snapshot.model_dump(exclude={"rows"}).items():
            setattr(record, key, value)
        record.rows = [row.model_dump(mode="json") for row in snapshot.rows]
        # status нужен прежнему контуру запрета правок; исходный статус хранится отдельно.
        record.status = "closed" if snapshot.closed_at else snapshot.source_status
        if imported or record.imported_at is None:
            record.imported_at = datetime.now(UTC)
        after = statement_snapshot(record).model_dump(mode="json")
        if before is None or {k: v for k, v in before.items() if k != "imported_at"} != {
            k: v for k, v in after.items() if k != "imported_at"
        }:
            self.session.add(
                AuditRecord(
                    id=uuid4(),
                    entity="statement",
                    entity_id=record.id,
                    action="imported" if imported else "updated",
                    actor_id=actor,
                    before=before,
                    after=after,
                    created_at=datetime.now(UTC),
                )
            )
            if event_type is not None:
                if event_type not in {"statement.formed", "statement.closed"}:
                    raise ApiError(503, "statement_event_unavailable", "Тип события не согласован")
                event_id, now = uuid4(), datetime.now(UTC)
                envelope: dict[str, object] = {
                    "specversion": "1.0",
                    "id": str(event_id),
                    "source": "/lks/statements",
                    "type": event_type,
                    "subject": str(record.id),
                    "time": now.isoformat(),
                    "datacontenttype": "application/json",
                    "data": {
                        "statement_id": str(record.id),
                        "offering_id": str(record.offering_id),
                        "period_id": str(record.period_id),
                        "source_guid": str(record.source_guid),
                        "version": record.version,
                    },
                }
                self.session.add(
                    StatementEvent(
                        id=event_id,
                        statement_id=record.id,
                        event_type=event_type,
                        envelope=envelope,
                        created_at=now,
                        attempts=0,
                    )
                )
        await self.session.flush()
        return record
