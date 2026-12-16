"""Хранение проверенного снимка правил и контроль его локальных привязок."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.domain.brs import ALGORITHM_VERSION, GradingRules, calculation_events
from app.models.grading_management import OfferingGradingRevision
from app.models.grading_rules import GradingRuleSnapshot
from app.models.journal import Offering


def rule_revision(rules: GradingRules) -> str:
    """Связать отпечаток эффективных правил с версией вычислительного ядра."""
    serialized = rules.model_dump(mode="json")
    # Пустые расширения не меняют отпечатки уже импортированных исходных правил.
    for name in ("local_controls", "archived_controls", "control_labels"):
        if not serialized[name]:
            serialized.pop(name)
    payload = {"algorithm": ALGORITHM_VERSION, "rules": serialized}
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

    async def pending_lessons(self, offering: Offering) -> set[UUID]:
        """Найти занятия новой редакции без колонки в действующих правилах под блокировкой offering."""
        payload = await self._session.scalar(
            select(OfferingGradingRevision.payload)
            .where(
                OfferingGradingRevision.offering_id == offering.id,
                OfferingGradingRevision.status.in_(("draft", "review", "approved")),
            )
            .order_by(OfferingGradingRevision.version.desc())
            .limit(1)
        )
        if payload is None:
            return set()
        pending = {
            event.lesson_id
            for event in calculation_events(GradingRules.model_validate(payload))
            if event.lesson_id is not None
        }
        current = await self.read(offering)
        if current is not None:
            pending.difference_update(
                event.lesson_id for event in calculation_events(current.rules) if event.lesson_id is not None
            )
        return pending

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
        existing = await self._session.get(GradingRuleSnapshot, offering.id)
        source_payload = existing.source_payload if existing else None
        source_imported_at = existing.source_imported_at if existing else None
        if rules.origin == "tandem_import":
            source_payload, source_imported_at = rules.model_dump(mode="json"), now
            if existing is not None and existing.payload.get("origin") == "local_approved":
                current = GradingRules.model_validate(existing.payload)
                if current.source_journal_guid != rules.source_journal_guid:
                    raise ApiError(
                        409, "grading_source_identity_changed", "Применённая схема связана с другим журналом"
                    )
                existing.source_payload, existing.source_imported_at = source_payload, now
                return CheckedRules(current, existing.revision, existing.imported_at)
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
                source_payload=source_payload,
                source_imported_at=source_imported_at,
            )
        )
        await self._session.flush()
        return CheckedRules(rules, revision, now)

    async def read_source(self, offering: Offering) -> CheckedRules | None:
        """Получить последнюю импортированную основу, не применяя её поверх локальной approved-версии."""
        current = await self.read(offering)
        if current is None:
            return None
        snapshot = await self._session.get(GradingRuleSnapshot, offering.id)
        if snapshot is None or snapshot.source_payload is None:
            return current
        try:
            source = GradingRules.model_validate(snapshot.source_payload)
        except ValidationError as exc:
            raise ApiError(503, "brs_rules_inconsistent", "Некорректная импортированная основа") from exc
        if (
            source.source_journal_guid != snapshot.source_journal_guid
            or source.source_period_guid != offering.period_id
            or offering.curriculum_unit_id
            not in {source.source_registry_guid, source.source_registry_part_guid}
            or source.origin != "tandem_import"
        ):
            raise ApiError(
                503, "brs_mapping_inconsistent", "Импортированная основа не соответствует дисциплине"
            )
        return CheckedRules(
            source, rule_revision(source), snapshot.source_imported_at or snapshot.imported_at
        )
