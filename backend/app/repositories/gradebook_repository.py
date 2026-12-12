"""Атомарная запись локальных проекций зачётки по внешним ключам."""

from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.gradebook import GradebookEntry, RetakeHistory, TranscriptSnapshot


class GradebookRepository:
    """Репозиторий проекций с защитой от устаревших снимков и переадресации."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def import_projection(self, row: GradebookEntry | RetakeHistory | TranscriptSnapshot) -> UUID:
        """Сохранить полное состояние строки источника в транзакции вызывающего кода."""
        if not row.source.strip() or not row.external_id.strip() or row.observed_at.utcoffset() is None:
            raise ValueError("Для импорта нужна внешняя идентичность и время снимка с часовым поясом")

        model: type[GradebookEntry] | type[RetakeHistory] | type[TranscriptSnapshot]
        if isinstance(row, RetakeHistory):
            model = RetakeHistory
            owner = model.gradebook_entry_id
        else:
            model = GradebookEntry if isinstance(row, GradebookEntry) else TranscriptSnapshot
            owner = model.student_id
        protected = {"id", "local_state", "source", "external_id", owner.key}
        values = {
            column.key: getattr(row, column.key)
            for column in row.__mapper__.column_attrs
            if column.key not in {"id", "local_state"}
        }
        statement = insert(model).values(values)
        upsert = statement.on_conflict_do_update(
            index_elements=[model.source, model.external_id],
            set_={key: statement.excluded[key] for key in values.keys() - protected},
            where=and_(
                owner == statement.excluded[owner.key],
                model.observed_at < statement.excluded.observed_at,
            ),
        )
        projection_id = (await self._session.scalars(upsert.returning(model.id))).one_or_none()
        if projection_id is not None:
            return projection_id

        existing = await self._session.execute(
            select(model.id, owner).where(model.source == row.source, model.external_id == row.external_id)
        )
        projection_id, owner_id = existing.one()
        if owner_id != values[owner.key]:
            raise ValueError("Внешняя запись зачётки уже связана с другим владельцем")
        return projection_id
