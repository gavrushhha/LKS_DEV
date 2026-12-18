"""Выдача проверенного файла после авторизации с обязательной записью аудита."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.integrations.sick_leave_files import SickLeaveFiles
from app.models.journal import AuditRecord
from app.models.sick_leave import SickLeave, SickLeaveUpload


async def read_sick_leave_file(
    session: AsyncSession,
    files: SickLeaveFiles,
    doc: SickLeave,
    actor: UUID,
) -> tuple[bytes, str]:
    """Прочитать проверенный файл уже авторизованной справки и записать аудит в транзакцию вызывающего."""
    if doc.status != "submitted" or doc.file_id is None or doc.consent_at is None:
        raise ApiError(409, "sick_leave_not_submitted", "Скачивание доступно после отправки справки")
    upload = await session.scalar(
        select(SickLeaveUpload).where(
            SickLeaveUpload.sick_leave_id == doc.id,
            SickLeaveUpload.file_id == doc.file_id,
        )
    )
    if upload is None:
        raise ApiError(404, "sick_leave_file_missing", "Нет проверенного файла справки")
    content = await files.download(upload.file_id, upload.media_type, upload.size_bytes)
    session.add(
        AuditRecord(
            entity="sick_leave",
            entity_id=doc.id,
            action="downloaded",
            actor_id=actor,
            before=None,
            after={"file_id": str(doc.file_id), "status": doc.status},
            created_at=datetime.now(UTC),
        )
    )
    await session.flush()
    return content, upload.media_type
