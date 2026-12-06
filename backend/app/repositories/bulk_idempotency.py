"""Резервирование идемпотентных операций журнала на 24 часа."""

from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.models.journal import AttendanceBulkRequestRecord, BulkRequestRecord, BulkRequestRecordBase


async def reserve_bulk_request(
    session: AsyncSession,
    key: UUID,
    actor_id: UUID,
    offering_id: UUID,
    operation: Literal["attendance:bulk", "grades:bulk"],
    request_hash: str,
    now: datetime,
) -> tuple[BulkRequestRecordBase, bool]:
    """Зарезервировать ключ в текущей транзакции или прочитать прежний результат."""
    model = AttendanceBulkRequestRecord if operation == "attendance:bulk" else BulkRequestRecord
    reservation = (
        insert(model)
        .values(
            key=key,
            actor_id=actor_id,
            offering_id=offering_id,
            request_hash=request_hash,
            expires_at=now + timedelta(hours=24),
            result=None,
        )
        .on_conflict_do_update(
            index_elements=[
                model.key,
                model.actor_id,
                model.offering_id,
            ],
            set_={"request_hash": request_hash, "expires_at": now + timedelta(hours=24), "result": None},
            where=model.expires_at <= now,
        )
        .returning(model.key)
    )
    reserved = await session.scalar(reservation)
    record = await session.scalar(
        select(model)
        .where(
            model.key == key,
            model.actor_id == actor_id,
            model.offering_id == offering_id,
        )
        .with_for_update()
    )
    if record is None:
        raise ApiError(503, "idempotency_unavailable", "Результат запроса недоступен")
    if reserved is None:
        if record.request_hash != request_hash:
            raise ApiError(409, "idempotency_conflict", "Ключ уже использован для другого запроса")
        if record.result is None:
            raise ApiError(503, "idempotency_unavailable", "Результат запроса недоступен")
    return record, reserved is not None
