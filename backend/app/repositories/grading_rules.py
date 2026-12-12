"""Хранение проверенного снимка правил и контроль его локальных привязок."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.domain.brs import ALGORITHM_VERSION, GradingRules
from app.models.grading_rules import GradingRuleSnapshot
from app.models.journal import Offering


def rule_revision(rules: GradingRules) -> str:
    """Связать отпечаток эффективных правил с версией вычислительного ядра."""
    payload = {"algorithm": ALGORITHM_VERSION, "rules": rules.model_dump(mode="json")}
    return sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


@dataclass(frozen=True)
class CheckedRules:
    """Привязанные правила с версией и временем последнего подтверждённого импорта."""

    rules: GradingRules
    revision: str
    imported_at: datetime


class GradingRuleRepository:
    """Снимки локального чтения, не создающие независимых правил мастер-системы."""

    def __init__(self, session: AsyncSession) -> None:
        """Принять сессию общего пула приложения."""
        self._session = session

    async def read(self, offering: Offering) -> CheckedRules | None:
        """Проверить идентичность, область и отпечаток сохранённых правил."""
        snapshot = await self._session.get(GradingRuleSnapshot, offering.id)
        if snapshot is None:
            return None
        try:
            rules = GradingRules.model_validate(snapshot.payload)
        except ValidationError as exc:
            raise ApiError(503, "brs_rules_inconsistent", "Некорректный снимок правил БРС") from exc
        if (
            snapshot.bound_period_id != offering.period_id
            or snapshot.bound_curriculum_unit_id != offering.curriculum_unit_id
            or snapshot.bound_group_id != offering.group_id
            or rules.source_period_guid != offering.period_id
            or offering.curriculum_unit_id
            not in {rules.source_registry_guid, rules.source_registry_part_guid}
            or snapshot.source_journal_guid != rules.source_journal_guid
            or snapshot.revision != rule_revision(rules)
        ):
            raise ApiError(
                503, "brs_mapping_inconsistent", "Привязки или версия правил БРС не совпадают с дисциплиной"
            )
        return CheckedRules(rules, snapshot.revision, snapshot.imported_at)

    async def save(self, offering: Offering, rules: GradingRules) -> CheckedRules:
        """Сохранить импортированные метаданные без изменения журнала и ведомости."""
        revision = rule_revision(rules)
        now = datetime.now(UTC)
        await self._session.merge(
            GradingRuleSnapshot(
                offering_id=offering.id,
                source_journal_guid=rules.source_journal_guid,
                bound_period_id=offering.period_id,
                bound_curriculum_unit_id=offering.curriculum_unit_id,
                bound_group_id=offering.group_id,
                revision=revision,
                payload=rules.model_dump(mode="json"),
                imported_at=now,
            )
        )
        await self._session.flush()
        return CheckedRules(rules, revision, now)
