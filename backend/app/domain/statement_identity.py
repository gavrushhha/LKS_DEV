"""Отпечаток подтверждённого пути мастер-ведомости к расчётному журналу."""

import json
from collections.abc import Mapping
from hashlib import sha256
from uuid import UUID


def statement_identity_digest(
    source_guid: UUID,
    version: int,
    journal_guid: UUID,
    period_guid: UUID,
    slots: Mapping[str, tuple[UUID, str, str, UUID]],
) -> str:
    """Связать документ и каждый слот с точными идентификаторами источника."""
    payload = {
        "source_guid": str(source_guid),
        "version": version,
        "journal_guid": str(journal_guid),
        "period_guid": str(period_guid),
        "slots": {
            slot: [str(student), group, wpe_id, str(wpe_guid)]
            for slot, (student, group, wpe_id, wpe_guid) in slots.items()
        },
    }
    return sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
