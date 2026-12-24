"""Транзакционное хранение проекций ведомостей и их событий."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, DateTime, String, and_, cast, false, func, or_, select, text, true
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.deps import User
from app.core.errors import ApiError
from app.domain.statement_workflow import SOURCE_STATES, statement_state
from app.events.gradebook import mark_gradebook_updated
from app.models.gradebook import JOURNAL_PROJECTION_SOURCE, GradebookEntry
from app.models.grading_scale import GradingScale
from app.models.journal import AuditRecord, Offering, Statement
from app.models.statement_support import (
    StatementEvent,
    StatementFile,
    StatementImportRequest,
    StatementPeriod,
    StatementRevision,
)
from app.repositories.teaching import teaches
from app.schemas.statements import SourceStatement, StatementMutation, StatementResponse


def statement_snapshot(record: Statement) -> StatementResponse:
    """Получить типизированную карточку без выдуманной идентичности старых строк."""
    if not all((record.source_guid, record.kind, record.source_status, record.imported_at)):
        raise ApiError(503, "statement_mapping_unavailable", "Ведомость ещё не связана с источником")
    return StatementResponse.model_validate(
        {
            "id": record.id,
            "source_guid": record.source_guid,
            "source_identity_hash": record.source_identity_hash,
            "offering_id": record.offering_id,
            "period_id": record.period_id,
            "kind": record.kind,
            "source_status": record.source_status,
            "workflow_state": record.workflow_state,
            "workflow_revision": record.workflow_revision,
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
            "source_signature_confirmed": record.source_signature_confirmed,
            "closed_at": record.closed_at,
            "template_id": record.template_id,
            "imported_at": record.imported_at,
        }
    )


def _same_decimal(left: str | None, right: str | None) -> bool:
    if left is None or right is None:
        return left is right
    try:
        first, second = Decimal(left), Decimal(right)
    except InvalidOperation:
        return False
    return first.is_finite() and second.is_finite() and first == second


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

    async def validate_fill(self, offering: Offering, data: StatementMutation) -> None:
        """Проверить локальную шкалу без самостоятельной формулы рейтинга."""
        scale = (
            await self.session.get(GradingScale, offering.grading_scale_id)
            if offering.grading_scale_id
            else None
        )
        for row in data.rows:
            if "final_mark" in row.model_fields_set and row.final_mark is not None:
                if scale is None or row.final_mark not in scale.values:
                    raise ApiError(400, "grade_out_of_scale", "Оценка не входит в шкалу дисциплины")
            if row.final_points is not None and not 0 <= row.final_points <= 10:
                raise ApiError(400, "grade_out_of_scale", "Баллы итогового контроля должны быть от 0 до 10")

    async def archive(self, record: Statement, actor: UUID, action: str, reason: str | None) -> None:
        """Сохранить неизменяемый снимок перед заменой текущей локальной редакции."""
        if await self.session.get(StatementRevision, (record.id, record.workflow_revision)) is None:
            self.session.add(
                StatementRevision(
                    statement_id=record.id,
                    revision=record.workflow_revision,
                    snapshot=statement_snapshot(record).model_dump(mode="json")
                    | {"source_identity_hash": record.source_identity_hash},
                    actor_id=actor,
                    reason=reason,
                    action=action,
                    created_at=datetime.now(UTC),
                )
            )

    async def add_file(self, record: StatementFile) -> None:
        """Сохранить метаданные подтверждённого объекта в текущей транзакции."""
        self.session.add(record)
        await self.session.flush()

    async def file(self, file_id: UUID) -> StatementFile | None:
        """Прочитать ссылку files по её случайному идентификатору."""
        return await self.session.get(StatementFile, file_id)

    async def generation(self, offering_id: UUID, period_id: UUID) -> int:
        """Получить текущее поколение периода без отмены ограничений отдельных документов."""
        period = await self.session.get(StatementPeriod, (offering_id, period_id))
        return period.generation if period else 1

    async def open_period(self, offering_id: UUID, period_id: UUID, actor: UUID, reason: str) -> None:
        """Зафиксировать открытие руководителем УО внутри общей блокировки offering."""
        period = await self.session.get(StatementPeriod, (offering_id, period_id))
        if period is None:
            period = StatementPeriod(offering_id=offering_id, period_id=period_id, generation=1)
            self.session.add(period)
        period.generation += 1
        period.reopened_at, period.reopened_by, period.reason = datetime.now(UTC), actor, reason
        await self.session.flush()

    async def _reopened_gradebook_students(self, record: Statement) -> set[UUID]:
        """Найти владельцев локальных итогов, устаревших при смене поколения периода."""
        students = await self.session.scalars(
            select(GradebookEntry.student_id)
            .join(Statement, cast(Statement.id, String) == GradebookEntry.source_statement_id)
            .where(
                GradebookEntry.source == JOURNAL_PROJECTION_SOURCE,
                GradebookEntry.publication_state == "published",
                GradebookEntry.offering_id == record.offering_id,
                Statement.offering_id == record.offering_id,
                Statement.period_id == record.period_id,
                or_(Statement.period_generation < record.period_generation, Statement.id == record.id),
            )
            .distinct()
        )
        return set(students)

    async def period_closed(self, offering_id: UUID, period_id: UUID) -> bool:
        """Проверить закрытие текущего поколения выбранного периода."""
        generation = await self.generation(offering_id, period_id)
        return bool(
            await self.session.scalar(
                select(
                    select(Statement.id)
                    .where(
                        Statement.offering_id == offering_id,
                        Statement.period_id == period_id,
                        Statement.period_generation >= generation,
                        or_(Statement.status == "closed", Statement.closed_at.is_not(None)),
                    )
                    .exists()
                )
            )
        )

    async def revision(self, statement_id: UUID, revision: int) -> StatementRevision:
        """Прочитать неизменяемую локальную редакцию по её точному ключу."""
        result = await self.session.get(StatementRevision, (statement_id, revision))
        if result is None:
            raise ApiError(404, "statement_version_not_found", "Редакция ведомости не найдена")
        return result

    async def revisions(self, statement_id: UUID) -> list[StatementRevision]:
        """Получить список архивных редакций без изменения снимков."""
        return list(
            await self.session.scalars(
                select(StatementRevision)
                .where(StatementRevision.statement_id == statement_id)
                .order_by(StatementRevision.revision.desc())
            )
        )

    async def last_rating_snapshot(self, record: Statement) -> StatementResponse | None:
        """Прочитать редакцию после штатного расчёта в текущем поколении периода."""
        before = aliased(StatementRevision)
        snapshot = await self.session.scalar(
            select(StatementRevision.snapshot)
            .join(
                before,
                and_(
                    before.statement_id == StatementRevision.statement_id,
                    before.revision + 1 == StatementRevision.revision,
                ),
            )
            .outerjoin(
                StatementPeriod,
                and_(
                    StatementPeriod.offering_id == record.offering_id,
                    StatementPeriod.period_id == record.period_id,
                ),
            )
            .where(
                StatementRevision.statement_id == record.id,
                before.action == "refresh_rating",
                StatementRevision.revision < record.workflow_revision,
                or_(StatementPeriod.reopened_at.is_(None), before.created_at >= StatementPeriod.reopened_at),
            )
            .order_by(StatementRevision.revision.desc())
            .limit(1)
        )
        return StatementResponse.model_validate(snapshot) if snapshot is not None else None

    async def replacement_predecessor(
        self, record: Statement, predecessor_id: UUID
    ) -> tuple[StatementResponse, bool] | None:
        """Найти утратившее силу последнее закрытие и признак единственности его редакции."""
        period = await self.session.get(StatementPeriod, (record.offering_id, record.period_id))
        previous = await self.session.get(Statement, predecessor_id)
        if (
            period is None
            or record.closed_at is None
            or record.closed_at <= period.reopened_at
            or record.period_generation != period.generation
            or previous is None
            or (previous.offering_id, previous.period_id) != (record.offering_id, record.period_id)
        ):
            return None

        reopened = (
            await self.session.scalars(
                select(StatementRevision.snapshot)
                .where(
                    StatementRevision.statement_id == predecessor_id,
                    StatementRevision.action == "reopen",
                    StatementRevision.revision < previous.workflow_revision,
                )
                .order_by(StatementRevision.revision.desc())
                .limit(2)
            )
        ).all()
        if previous.status == "closed":
            if previous.period_generation >= period.generation:
                return None
            snapshot = statement_snapshot(previous)
            only_closure = not reopened
        elif reopened:
            snapshot = StatementResponse.model_validate(reopened[0])
            only_closure = len(reopened) == 1
        else:
            return None

        if (
            (snapshot.id, snapshot.offering_id, snapshot.period_id)
            != (predecessor_id, record.offering_id, record.period_id)
            or snapshot.closed_at is None
            or snapshot.closed_at >= period.reopened_at
            or snapshot.source_identity_hash is None
        ):
            return None
        return snapshot, only_closure

    async def has_earlier_closure(self, proof: StatementResponse) -> bool:
        """Проверить, хранит ли архив другое время закрытия этой ведомости."""
        archived_close = StatementRevision.snapshot["closed_at"].as_string()
        return bool(
            await self.session.scalar(
                select(
                    select(1)
                    .where(
                        StatementRevision.statement_id == proof.id,
                        StatementRevision.revision < proof.workflow_revision,
                        archived_close.is_not(None),
                        cast(archived_close, DateTime(timezone=True)) != proof.closed_at,
                    )
                    .exists()
                )
            )
        )

    async def get(self, statement_id: UUID) -> Statement:
        """Получить сохранённую ведомость по локальному идентификатору."""
        record = await self.session.get(Statement, statement_id, populate_existing=True)
        if record is None:
            raise ApiError(404, "statement_not_found", "Ведомость не найдена")
        return record

    async def find_source(self, source_guid: UUID) -> Statement | None:
        """Получить текущую проекцию GUID под блокировкой для проверки обеих областей."""
        return await self.session.scalar(
            select(Statement).where(Statement.source_guid == source_guid).with_for_update()
        )

    async def candidates(self, user: User, source_status: str | None) -> list[tuple[Statement, Offering]]:
        """Ограничить SQL серверными ролями до загрузки проекций и ресурсной проверки."""
        roles = set(user.roles)
        scope: ColumnElement[bool] = true() if roles & {"methodist", "admin"} else false()
        if not roles & {"methodist", "admin"}:
            if "teacher" in roles:
                try:
                    teacher_id = UUID(user.id)
                except ValueError:
                    pass
                else:
                    scope = or_(scope, teaches(teacher_id))
            if "curator" in roles and user.schedule_group_ids:
                groups = user.schedule_group_ids
                if self.session.get_bind().dialect.name == "postgresql":
                    elements = (
                        func.jsonb_array_elements(Statement.rows).table_valued("value").alias("row_scope")
                    )
                    row_group = cast(elements.c.value, JSONB)["group_id"].astext
                else:
                    elements = func.json_each(Statement.rows).table_valued("key", "value").alias("row_scope")
                    row_group = func.json_extract(elements.c.value, "$.group_id")
                foreign_group = (
                    select(1)
                    .select_from(elements)
                    .where(or_(row_group.is_(None), row_group.not_in(groups)))
                    .correlate(Statement)
                    .exists()
                )
                scope = or_(scope, and_(Offering.group_id.in_(groups), ~foreign_group))
        query = (
            select(Statement, Offering)
            .join(Offering, Offering.id == Statement.offering_id)
            .where(Statement.source_guid.is_not(None), scope)
        )
        if source_status is not None:
            query = query.where(Statement.source_status == source_status)
        return [(row[0], row[1]) for row in (await self.session.execute(query.order_by(Statement.id))).all()]

    async def lock_source(self, source_guid: UUID) -> None:
        """Сериализовать чтение и импорт GUID, включая ещё не созданную проекцию."""
        await self.session.execute(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtextextended("lks.statement.import:" + str(source_guid), 0)
                )
            )
        )

    async def reserve_import(
        self, key: UUID, actor_id: UUID, request_hash: str, now: datetime
    ) -> tuple[StatementImportRequest, bool]:
        """Атомарно зарезервировать ключ пользователя на 24 часа в текущей транзакции."""
        model = StatementImportRequest
        reserved = await self.session.scalar(
            insert(model)
            .values(
                key=key,
                actor_id=actor_id,
                request_hash=request_hash,
                expires_at=now + timedelta(hours=24),
                result=None,
            )
            .on_conflict_do_update(
                index_elements=[model.key, model.actor_id],
                set_={"request_hash": request_hash, "expires_at": now + timedelta(hours=24), "result": None},
                where=model.expires_at <= now,
            )
            .returning(model.key)
        )
        record = await self.session.scalar(
            select(model)
            .where(model.key == key, model.actor_id == actor_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if record is None or (reserved is None and record.result is None):
            raise ApiError(503, "idempotency_unavailable", "Результат подготовки ведомости недоступен")
        return record, reserved is not None

    async def _office_confirmation(self, record: Statement, incoming: SourceStatement) -> bool:
        """Сверить исходные даты новой редакции до объединения с локальными реквизитами."""
        stage = statement_state(
            incoming.source_status,
            fixed_at=incoming.fixed_at,
            signed_at=incoming.signed_at if incoming.signature_observed else None,
            signature_stub=incoming.signature_stub if incoming.signature_observed else False,
            closed_at=incoming.closed_at,
        )
        if stage not in {"formed", "signed", "closed"}:
            return False
        incoming_dates = (
            incoming.fixed_at,
            incoming.signed_at if incoming.signature_observed else None,
            incoming.closed_at,
        )
        # Из JSON выбираются только реквизиты: строки и результаты архивов не загружаются.
        history = await self.session.stream(
            select(
                StatementRevision.snapshot["fixed_at"].as_string(),
                StatementRevision.snapshot["signed_at"].as_string(),
                StatementRevision.snapshot["closed_at"].as_string(),
            ).where(
                StatementRevision.statement_id == record.id,
                StatementRevision.action.in_({"return", "annul", "reopen"}),
            )
        )
        found = False
        try:
            async for dates in history:
                found = True
                for current, archived in zip(incoming_dates, dates, strict=True):
                    if current is not None and archived is not None:
                        previous = datetime.fromisoformat(archived).astimezone(UTC)
                        if current == previous:
                            raise ApiError(
                                409, "statement_sync_conflict", "Источник повторяет отменённую редакцию УО"
                            )
        finally:
            await history.close()
        if not found:
            return False
        if (
            incoming.fixed_at is None
            or (record.fixed_at is not None and incoming.fixed_at != record.fixed_at)
            or (incoming.closed_at is not None and incoming.closed_at < incoming.fixed_at)
        ):
            raise ApiError(
                409, "statement_sync_conflict", "Источник не подтвердил реквизиты новой редакции УО"
            )
        return True

    async def save(
        self,
        snapshot: SourceStatement,
        actor: UUID,
        *,
        imported: bool,
        event_type: str | None = None,
        action: str = "updated",
        reason: str | None = None,
    ) -> Statement:
        """Сохранить представление, аудит и предметное событие одной транзакцией."""
        if imported and self.session.bind is not None and self.session.bind.dialect.name == "postgresql":
            # Настройка действует только внутри текущей транзакции импорта.
            await self.session.execute(text("SET LOCAL lks.tandem_capture = 'off'"))
        record = await self.session.scalar(
            select(Statement).where(Statement.source_guid == snapshot.source_guid).with_for_update()
        )
        previous_snapshot = statement_snapshot(record) if record is not None else None
        before = previous_snapshot.model_dump(mode="json") if previous_snapshot is not None else None
        previous_identity = record.source_identity_hash if record else None
        if imported and record is not None:
            if snapshot.source_identity_hash is None:
                snapshot = snapshot.model_copy(update={"source_identity_hash": previous_identity})
            elif (
                previous_identity is not None
                and previous_identity != snapshot.source_identity_hash
                and (
                    record.local_pending
                    or record.status in {"formed", "signed", "closed"}
                    or record.fixed_at is not None
                    or record.signed_at is not None
                    or record.closed_at is not None
                    or record.signature_stub
                )
            ):
                raise ApiError(409, "statement_sync_conflict", "Подтверждённая привязка редакции изменилась")
        office_confirmation = (
            await self._office_confirmation(record, snapshot) if imported and record is not None else False
        )
        if imported and record is not None:
            snapshot = snapshot.model_copy(
                update={field: getattr(record, field) for field in snapshot.unobserved_fields}
            )
        if (
            imported
            and record is not None
            and snapshot.source_status not in SOURCE_STATES
            and (record.offering_id, record.period_id, record.version)
            == (snapshot.offering_id, snapshot.period_id, snapshot.version)
        ):
            # Неподдержанный код блокирует запись независимо от совпадения результатов.
            # Неподтверждённые поля источника не заменяют локальные данные.
            source_unknown_status = snapshot.source_status
            incoming = snapshot
            incoming_stage = statement_state(
                incoming.source_status,
                fixed_at=incoming.fixed_at,
                signed_at=incoming.signed_at if incoming.signature_observed else None,
                signature_stub=incoming.signature_stub if incoming.signature_observed else False,
                closed_at=incoming.closed_at,
            )
            if (
                record.local_pending
                and record.pending_workflow_action in {"return", "annul", "reopen"}
                and incoming_stage in {"formed", "signed", "closed"}
                and not office_confirmation
            ):
                raise ApiError(409, "statement_sync_conflict", "Источник ещё не подтвердил новую редакцию УО")
            previous = statement_snapshot(record)
            snapshot = SourceStatement.model_validate(
                previous.model_dump(exclude={"id", "imported_at"})
                | {"source_identity_hash": previous.source_identity_hash}
            )
            snapshot = snapshot.model_copy(
                update={
                    "source_status": source_unknown_status,
                    "fixed_at": previous.fixed_at or incoming.fixed_at,
                    "closed_at": previous.closed_at or incoming.closed_at,
                    "signed_at": previous.signed_at
                    or (incoming.signed_at if incoming.signature_observed else None),
                    "signed_by": previous.signed_by
                    or (incoming.signed_by if incoming.signature_observed else None),
                    "signature_stub": previous.signature_stub
                    or (incoming.signature_stub if incoming.signature_observed else False),
                    "signature_observed": incoming.signature_observed,
                    "source_signature_confirmed": previous.source_signature_confirmed
                    or incoming.source_signature_confirmed,
                    "workflow_state": record.workflow_state
                    or (
                        record.status
                        if record.status in {"formed", "signed", "closed"}
                        and statement_state(
                            "unobserved",
                            fixed_at=previous.fixed_at,
                            signed_at=previous.signed_at,
                            signature_stub=previous.signature_stub,
                            closed_at=previous.closed_at,
                        )
                        != record.status
                        else None
                    ),
                }
            )
        was_closed = record is not None and (record.closed_at is not None or record.status == "closed")
        is_closed = (
            statement_state(
                snapshot.source_status,
                workflow_state=snapshot.workflow_state,
                fixed_at=snapshot.fixed_at,
                signed_at=snapshot.signed_at,
                signature_stub=snapshot.signature_stub,
                closed_at=snapshot.closed_at,
            )
            == "closed"
        )
        if event_type not in {None, "statement.formed", "statement.closed"}:
            raise ApiError(503, "statement_event_unavailable", "Тип события не согласован")
        if (imported and event_type is not None) or (
            not imported and ((event_type == "statement.closed") != (is_closed and not was_closed))
        ):
            raise ApiError(503, "statement_event_unavailable", "Событие не соответствует переходу")
        if imported and record is not None:
            existing_order = [str(row["source_slot_id"]) for row in record.rows]
            incoming_rows = {row.source_slot_id: row for row in snapshot.rows}
            if set(existing_order) == set(incoming_rows):
                snapshot = snapshot.model_copy(
                    update={"rows": [incoming_rows[slot] for slot in existing_order]}
                )
            previous = statement_snapshot(record)
            previous_rows = {row.source_slot_id: row for row in previous.rows}
            merged_rows = []
            for row in snapshot.rows:
                old = previous_rows.get(row.source_slot_id)
                update: dict[str, object] = {}
                if old is not None:
                    # Источник и расчёт могут по-разному записывать одно десятичное число.
                    row = row.model_copy(
                        update={
                            field: getattr(old, field)
                            for field in ("current_rating", "total")
                            if _same_decimal(getattr(row, field), getattr(old, field))
                        }
                    )
                    observed = (
                        "source_slot_id",
                        "student_id",
                        "group_id",
                        "student_name",
                        "current_rating",
                        "final_mark",
                        "admitted",
                        "final_points",
                    )
                    same_results = record.version == snapshot.version and all(
                        getattr(row, key) == getattr(old, key) for key in observed
                    )
                    for field in row.unobserved_fields:
                        if same_results or (
                            field == "final_points_entered" and row.final_points == old.final_points
                        ):
                            update[field] = getattr(old, field)
                merged_rows.append(row.model_copy(update=update))
            snapshot = snapshot.model_copy(update={"rows": merged_rows})
            wire_stage = statement_state(
                snapshot.source_status,
                fixed_at=snapshot.fixed_at,
                signed_at=snapshot.signed_at if snapshot.signature_observed else None,
                signature_stub=snapshot.signature_stub if snapshot.signature_observed else False,
                closed_at=snapshot.closed_at,
            )
            # Неизвестный код не подтверждает редактируемую локальную стадию.
            if snapshot.source_status not in SOURCE_STATES and record.status == "draft":
                snapshot = snapshot.model_copy(update={"workflow_state": None})
            elif snapshot.workflow_state is None and wire_stage == record.status:
                snapshot = snapshot.model_copy(update={"workflow_state": record.workflow_state})
            if (
                record.source_signature_confirmed
                and not snapshot.source_signature_confirmed
                and not is_closed
            ):
                raise ApiError(
                    409, "statement_signature_conflict", "Снятие подтверждения источника требует сверки"
                )
            previous_signature = (record.signed_at, record.signed_by, record.signature_stub)
            incoming_signature = (snapshot.signed_at, snapshot.signed_by, snapshot.signature_stub)
            signed = any(previous_signature) or record.status == "signed"
            fixed = (
                signed or record.fixed_at is not None or record.status in {"formed", "closed"} or was_closed
            )
            if record.local_pending:
                wire_stage = statement_state(
                    snapshot.source_status,
                    fixed_at=snapshot.fixed_at,
                    signed_at=snapshot.signed_at if snapshot.signature_observed else None,
                    signature_stub=snapshot.signature_stub if snapshot.signature_observed else False,
                    closed_at=snapshot.closed_at,
                )
                if (
                    record.pending_workflow_action in {"return", "annul", "reopen"}
                    and wire_stage != "draft"
                    and snapshot.source_status in SOURCE_STATES
                    and not office_confirmation
                ):
                    raise ApiError(
                        409, "statement_sync_conflict", "Источник ещё не подтвердил новую редакцию УО"
                    )
                excluded = {
                    "id",
                    "imported_at",
                    "number",
                    "source_status",
                    "closed_at",
                    "signed_at",
                    "signed_by",
                    "signature_stub",
                    "signature_observed",
                    "source_signature_confirmed",
                    "workflow_state",
                    "workflow_revision",
                }
                if (
                    record.fixed_at is None
                    and snapshot.fixed_at is not None
                    and wire_stage in {"formed", "signed", "closed"}
                ):
                    excluded.add("fixed_at")
                if statement_snapshot(record).model_dump(exclude=excluded) != snapshot.model_dump(
                    exclude=excluded
                ):
                    code = (
                        "statement_signature_conflict"
                        if signed
                        else ("statement_fixed_conflict" if fixed else "statement_sync_conflict")
                    )
                    raise ApiError(409, code, "Локальная редакция ожидает сверки с мастером")
                ranks = {"draft": 0, "formed": 1, "signed": 2, "closed": 3}
                previous_stage = record.workflow_state or record.status
                if (
                    wire_stage in ranks
                    and previous_stage in ranks
                    and ranks[wire_stage] > ranks[previous_stage]
                ):
                    snapshot = snapshot.model_copy(update={"workflow_state": wire_stage})
                elif snapshot.source_status not in SOURCE_STATES and previous_stage in {
                    "draft",
                    record.source_status,
                }:
                    snapshot = snapshot.model_copy(update={"workflow_state": None})
                else:
                    snapshot = snapshot.model_copy(update={"workflow_state": record.workflow_state})
            if fixed:
                previous = statement_snapshot(record)
                metadata = {
                    "id",
                    "imported_at",
                    "number",
                    "source_status",
                    "closed_at",
                    "signed_at",
                    "signed_by",
                    "signature_stub",
                    "signature_observed",
                    "source_signature_confirmed",
                    "workflow_state",
                    "workflow_revision",
                }
                if (
                    record.fixed_at is None
                    and snapshot.fixed_at is not None
                    and wire_stage in {"formed", "signed", "closed"}
                ):
                    metadata.add("fixed_at")
                if previous.model_dump(exclude=metadata) != snapshot.model_dump(exclude=metadata):
                    code = "statement_signature_conflict" if signed else "statement_fixed_conflict"
                    raise ApiError(
                        409, code, "Зафиксированные данные требуют согласованной сверки с источником"
                    )
            if not snapshot.signature_observed:
                # Непрочитанная подпись источника не является командой отмены локального подтверждения.
                snapshot = snapshot.model_copy(
                    update={
                        "signed_at": record.signed_at,
                        "signed_by": record.signed_by,
                        "signature_stub": record.signature_stub,
                    }
                )
            elif any(previous_signature) and incoming_signature != previous_signature:
                raise ApiError(
                    409, "statement_signature_conflict", "Состояние подписи требует согласования с источником"
                )
            incoming_stage = statement_state(
                snapshot.source_status,
                workflow_state=snapshot.workflow_state,
                fixed_at=snapshot.fixed_at,
                signed_at=snapshot.signed_at,
                signature_stub=snapshot.signature_stub,
                closed_at=snapshot.closed_at,
            )
            incoming_signed = incoming_stage in {"signed", "closed"}
            incoming_fixed = incoming_stage in {"formed", "signed", "closed"}
            if record.status == "signed" and not (incoming_signed or is_closed):
                raise ApiError(
                    409, "statement_signature_conflict", "Снятие подписанной стадии требует сверки"
                )
            if record.status == "formed" and not (incoming_fixed or incoming_signed or is_closed):
                raise ApiError(
                    409, "statement_fixed_conflict", "Снятие зафиксированной стадии требует сверки"
                )
        if record is not None:
            if record.offering_id != snapshot.offering_id or record.period_id != snapshot.period_id:
                raise ApiError(
                    409, "statement_identity_conflict", "Источник изменил принадлежность ведомости"
                )
            if record.version > snapshot.version:
                raise ApiError(409, "statement_revision_conflict", "Получена устаревшая версия ведомости")
            if (
                (record.closed_at is not None or record.status == "closed")
                and not is_closed
                and action != "reopen"
            ):
                raise ApiError(409, "statement_reopen_unavailable", "Повторное открытие не согласовано")
        else:
            record = Statement(id=uuid4(), pdf_file_id=None)
            self.session.add(record)
        if before is not None:
            snapshot = snapshot.model_copy(update={"workflow_revision": record.workflow_revision})
            comparable = {key: value for key, value in before.items() if key not in {"id", "imported_at"}}
            changed = (
                comparable != snapshot.model_dump(mode="json")
                or previous_identity != snapshot.source_identity_hash
            )
            if not imported or changed:
                await self.archive(record, actor, action if not imported else "imported", reason)
                snapshot = snapshot.model_copy(update={"workflow_revision": record.workflow_revision + 1})
        wire_state = statement_state(
            snapshot.source_status,
            fixed_at=snapshot.fixed_at,
            signed_at=snapshot.signed_at if snapshot.signature_observed else None,
            signature_stub=snapshot.signature_stub if snapshot.signature_observed else False,
            closed_at=snapshot.closed_at,
        )
        accepted_stage = statement_state(
            snapshot.source_status,
            workflow_state=snapshot.workflow_state,
            fixed_at=snapshot.fixed_at,
            signed_at=snapshot.signed_at,
            signature_stub=snapshot.signature_stub,
            closed_at=snapshot.closed_at,
        )
        record.local_pending = (not imported) or bool(
            record.local_pending
            and (snapshot.source_status not in SOURCE_STATES or wire_state != accepted_stage)
        )
        if not imported:
            if record.pending_workflow_action not in {"return", "annul", "reopen"} or action in {
                "return",
                "annul",
                "reopen",
            }:
                record.pending_workflow_action = action
        elif not record.local_pending:
            record.pending_workflow_action = None
        if not imported or before is None or (is_closed and not was_closed):
            with self.session.no_autoflush:
                record.period_generation = await self.generation(snapshot.offering_id, snapshot.period_id)
        for key, value in snapshot.model_dump(exclude={"rows"}).items():
            setattr(record, key, value)
        record.source_identity_hash = snapshot.source_identity_hash
        record.rows = [row.model_dump(mode="json") for row in snapshot.rows]
        # status нужен прежнему контуру запрета правок; исходный статус хранится отдельно.
        record.status = statement_state(
            snapshot.source_status,
            workflow_state=snapshot.workflow_state,
            fixed_at=snapshot.fixed_at,
            signed_at=snapshot.signed_at,
            signature_stub=snapshot.signature_stub,
            closed_at=snapshot.closed_at,
        )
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
                        "workflow_revision": record.workflow_revision,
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
            affected = {row.student_id for row in snapshot.rows}
            if previous_snapshot is not None:
                affected.update(row.student_id for row in previous_snapshot.rows)
            if action == "reopen":
                affected.update(await self._reopened_gradebook_students(record))
            await mark_gradebook_updated(self.session, affected, "statement")
        await self.session.flush()
        return record
