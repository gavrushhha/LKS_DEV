"""Локальные стадии ведомости и подтверждённые коды снимка источника."""

from datetime import datetime

SOURCE_STATES = {
    "draft": "draft",
    "formed": "formed",
    "signed": "signed",
    "closed": "closed",
    "noMark": "draft",
    "partFill": "draft",
    "fullFill": "draft",
    "fixDocument": "formed",
    "readyClose": "signed",
}


def statement_state(
    source_status: str,
    *,
    workflow_state: str | None = None,
    fixed_at: datetime | None = None,
    signed_at: datetime | None = None,
    signature_stub: bool = False,
    closed_at: datetime | None = None,
) -> str:
    """Определить защитную стадию, сохранив неизвестность неподдержанного кода."""
    stage = workflow_state or SOURCE_STATES.get(source_status, source_status)
    if source_status not in SOURCE_STATES and stage == "draft":
        stage = source_status
    if closed_at is not None or stage == "closed":
        return "closed"
    if signed_at is not None or signature_stub or stage == "signed":
        return "signed"
    if fixed_at is not None or stage == "formed":
        return "formed"
    return stage
