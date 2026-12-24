"""Авторизованный workflow схем offerings и явное применение согласованной версии."""

from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from math import isfinite
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import User, grade_actor_id
from app.core.errors import ApiError
from app.domain.brs import WEIGHTED_SCRIPT, GradingRules, LocalControlElement, calculation_events
from app.events.outbox import publish
from app.events.types import GRADING_SCHEME_APPLIED
from app.integrations.access import AccessClient
from app.models.grading_management import (
    AppliedGradingScaleHistory,
    GradingScaleVersion,
    OfferingGradingBinding,
    OfferingGradingRevision,
)
from app.models.grading_scale import GradingScale
from app.models.journal import Attendance, AuditRecord, Grade, JournalStudent, Lesson, Offering, Statement
from app.repositories.grading_rules import CheckedRules, GradingRuleRepository, rule_revision
from app.repositories.journal_read_scope import JournalReadScope
from app.repositories.journal_summary import JournalSummaryRepository
from app.repositories.statement_state import read_statement_status, require_writable_statement
from app.repositories.teaching import assignment_is_active
from app.schemas.dictionaries import GradingScale as ScaleSchema
from app.schemas.grading_management import (
    ControlElementCreate,
    ControlElementPatch,
    OfferingSchemeResponse,
    SchemeAction,
    SchemeAssign,
    SchemeRevisionResponse,
    SchemeWeights,
)
from app.services.brs_calculation import TandemSummaryCalculation
from app.services.journal_read_access import JournalReadAccess


def _weights(rules: GradingRules) -> SchemeWeights | None:
    if rules.script_hash != WEIGHTED_SCRIPT:
        return None
    values = rules.coefficients.model_dump(exclude={"owners"})
    event_weights = {
        event.source_event_guid: event.weight
        for event in rules.events
        if event.kind == "action" and event.source_event_guid not in rules.archived_controls
    } | {event.id: event.weight for event in rules.local_controls if not event.archived}
    if any(value is None for value in (*values.values(), *event_weights.values())):
        return None
    return SchemeWeights.model_validate(values | {"event_weights": event_weights})


def _check_source_links(previous: GradingRules, source: GradingRules) -> None:
    """Не переносить оценку на другую колонку при смене основы или повторном назначении."""
    by_guid = {e.source_event_guid: e.lesson_id for e in source.events}
    by_lesson = {e.lesson_id: (e.source_event_guid, e.kind) for e in source.events if e.lesson_id}
    for event in previous.events:
        lesson, guid = event.lesson_id, event.source_event_guid
        if lesson is None:
            continue
        if (guid in by_guid and by_guid[guid] != lesson) or (
            lesson in by_lesson and by_lesson[lesson] != (guid, event.kind)
        ):
            raise ApiError(409, "grading_source_changed", "Изменилась привязка колонки к занятию")


def _rebase_draft(revision: OfferingGradingRevision, source: GradingRules) -> GradingRules:
    previous = GradingRules.model_validate(revision.payload)
    _check_source_links(previous, source)
    source_ids = {event.source_event_guid for event in source.events}
    # Из исчезнувших работ нужны только привязки к занятиям для истории оценок и посещаемости.
    events = (
        *source.events,
        *(
            event
            for event in previous.events
            if event.source_event_guid in previous.archived_controls
            and event.source_event_guid not in source_ids
            and event.lesson_id is not None
        ),
    )
    action_ids = {event.source_event_guid for event in events if event.kind == "action"}
    try:
        return GradingRules.model_validate(
            source.model_dump()
            | {
                "events": events,
                "origin": "local_draft",
                "local_revision_id": revision.id,
                "local_controls": previous.local_controls,
                "archived_controls": tuple(key for key in previous.archived_controls if key in action_ids),
                "control_labels": {
                    key: name for key, name in previous.control_labels.items() if key in action_ids
                },
            }
        )
    except ValidationError as exc:
        raise ApiError(
            409, "grading_source_changed", "Новые исходные правила конфликтуют с сохранёнными работами"
        ) from exc


class OfferingGradingService:
    """Доверенные зоны, отдельные grants и неизменяемые согласованные редакции."""

    def __init__(self, session: AsyncSession, access: AccessClient) -> None:
        """Принять общий пул и серверный источник прав."""
        self._session, self._access = session, access

    async def _write(self, user: User, offering_id: UUID, action: str, *, teacher: bool) -> Offering:
        roles = set(user.roles)
        if not roles & {"teacher", "methodist", "admin", "program_head", "department_staff"}:
            raise ApiError(403, "insufficient_scope", "Нет права управления схемой")
        grade_actor_id(user)
        offering = await self._session.scalar(
            select(Offering)
            .where(Offering.id == offering_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if offering is None:
            raise ApiError(404, "not_found", "Дисциплина не найдена")
        allowed = "admin" in roles or (
            action != "recall" and "methodist" in roles and offering.group_id in user.managed_group_ids
        )
        allowed |= (
            bool(roles & {"program_head", "department_staff"}) and offering_id in user.managed_offering_ids
        )
        allowed = allowed or (
            teacher
            and "teacher" in roles
            and str(offering.teacher_id) == user.id
            and await assignment_is_active(self._session, offering.id)
        )
        if not allowed:
            raise ApiError(403, "insufficient_scope", "Нет доверенной зоны управления")
        for kind, identifier in (("offering", str(offering_id)), ("group", offering.group_id)):
            if not await self._access.has_access(user.id, kind, identifier, "write"):
                raise ApiError(403, "insufficient_scope", "Нет ресурсного права управления")
        if action != "write" and not await self._access.has_access(
            user.id, "offering", str(offering_id), action
        ):
            raise ApiError(403, "insufficient_scope", "Нет отдельного полномочия перехода")
        status = await read_statement_status(self._session, offering.id)
        require_writable_statement(status)
        if self._session.get_bind().dialect.name == "postgresql":
            await self._session.execute(text("SET LOCAL lks.tandem_capture = 'off'"))
        return offering

    async def _latest(self, offering_id: UUID) -> OfferingGradingRevision | None:
        return await self._session.scalar(
            select(OfferingGradingRevision)
            .where(
                OfferingGradingRevision.offering_id == offering_id,
            )
            .order_by(OfferingGradingRevision.version.desc())
            .limit(1)
        )

    async def _draft(self, offering_id: UUID) -> tuple[OfferingGradingRevision, GradingRules]:
        revision = await self._latest(offering_id)
        if revision is None or revision.status != "draft":
            raise ApiError(
                409, "grading_revision_locked", "Для изменения нужен draft после отзыва согласования"
            )
        return revision, GradingRules.model_validate(revision.payload)

    async def control(
        self,
        user: User,
        offering_id: UUID,
        element_id: UUID | None,
        data: ControlElementCreate | ControlElementPatch | None,
    ) -> tuple[UUID, UUID]:
        """Создать, изменить или архивировать работу в draft с сохранением оценок и аудита."""
        async with self._session.begin():
            offering = await self._write(user, offering_id, "write", teacher=True)
            revision, rules = await self._draft(offering_id)
            before = revision.payload.copy()
            controls = list(rules.local_controls)
            source = next(
                (e for e in rules.events if e.source_event_guid == element_id and e.kind == "action"), None
            )
            local = next((e for e in controls if e.id == element_id), None)
            if element_id is None:
                if not isinstance(data, ControlElementCreate):
                    raise ApiError(400, "validation_error", "Нужны данные новой работы")
                lesson = await self._session.get(Lesson, data.lesson_id)
                if lesson is None or lesson.offering_id != offering_id:
                    raise ApiError(400, "invalid_lesson", "Занятие не относится к дисциплине")
                if await self._session.scalar(
                    select(Grade.id).where(Grade.lesson_id == data.lesson_id).limit(1)
                ):
                    raise ApiError(
                        409, "control_lesson_in_use", "Новая работа должна быть без прежних оценок"
                    )
                current = await GradingRuleRepository(self._session).read(offering)
                if any(e.lesson_id == data.lesson_id for e in calculation_events(rules)) or (
                    current is not None
                    and any(e.lesson_id == data.lesson_id for e in calculation_events(current.rules))
                ):
                    raise ApiError(409, "control_lesson_in_use", "У занятия уже есть элемент контроля")
                if data.module_id not in {e.module_id for e in rules.events}:
                    raise ApiError(400, "validation_error", "Модуль отсутствует в проверенных правилах")
                if rules.script_hash == WEIGHTED_SCRIPT and data.weight is None:
                    raise ApiError(400, "validation_error", "Для взвешенной формулы нужен вес")
                if rules.script_hash != WEIGHTED_SCRIPT and data.weight is not None:
                    raise ApiError(400, "validation_error", "Средний вариант не использует веса работ")
                element_id = uuid4()
                controls.append(LocalControlElement(id=element_id, **data.model_dump()))
                rules = rules.model_copy(update={"local_controls": tuple(controls)})
                action = "control_created"
            else:
                if source is None and local is None:
                    raise ApiError(404, "control_not_found", "Работа не найдена")
                if element_id in rules.archived_controls or (local is not None and local.archived):
                    raise ApiError(409, "control_archived", "Архивная работа неизменяема")
                if data is None:
                    if local is not None:
                        rules = rules.model_copy(
                            update={
                                "local_controls": tuple(
                                    e.model_copy(update={"archived": True}) if e.id == element_id else e
                                    for e in controls
                                )
                            }
                        )
                    else:
                        rules = rules.model_copy(
                            update={"archived_controls": (*rules.archived_controls, element_id)}
                        )
                    action = "control_archived"
                else:
                    if not isinstance(data, ControlElementPatch) or not data.model_fields_set:
                        raise ApiError(400, "validation_error", "Нужны изменяемые поля работы")
                    changes = data.model_dump(exclude_unset=True)
                    if (
                        "name" in changes
                        and changes["name"] is None
                        or "weight" in changes
                        and changes["weight"] is None
                    ):
                        raise ApiError(400, "validation_error", "Переданное поле не может быть null")
                    if "weight" in changes and rules.script_hash != WEIGHTED_SCRIPT:
                        raise ApiError(400, "validation_error", "Средний вариант не использует веса работ")
                    if local is not None:
                        rules = rules.model_copy(
                            update={
                                "local_controls": tuple(
                                    e.model_copy(update=changes) if e.id == element_id else e
                                    for e in controls
                                )
                            }
                        )
                    else:
                        labels = rules.control_labels | (
                            {element_id: data.name} if data.name is not None else {}
                        )
                        rules = rules.model_copy(
                            update={
                                "control_labels": labels,
                                "events": tuple(
                                    e.model_copy(
                                        update={
                                            "weight": data.weight,
                                            "weight_owner_id": f"local:{revision.id}",
                                        }
                                    )
                                    if e.source_event_guid == element_id and "weight" in changes
                                    else e
                                    for e in rules.events
                                ),
                            }
                        )
                    action = "control_updated"
            rules = GradingRules.model_validate(
                rules.model_dump() | {"origin": "local_draft", "local_revision_id": revision.id}
            )
            revision.payload, revision.edited_by = rules.model_dump(mode="json"), grade_actor_id(user)
            self._audit(
                user,
                offering,
                revision.id,
                action,
                {"element_id": str(element_id), "rules": revision.payload},
                before={"rules": before},
            )
            await self._session.flush()
            return revision.id, element_id

    def _audit(
        self,
        user: User,
        offering: Offering,
        revision_id: UUID,
        action: str,
        after: dict[str, object],
        *,
        before: Mapping[str, object] | None = None,
    ) -> None:
        self._session.add(
            AuditRecord(
                id=uuid4(),
                entity="grading_scheme",
                entity_id=revision_id,
                action=action,
                actor_id=grade_actor_id(user),
                before=dict(before) if before is not None else None,
                after=after | {"offering_id": str(offering.id), "group_id": offering.group_id},
                created_at=datetime.now(UTC),
            )
        )

    async def _scale(self, offering: Offering, scale_id: UUID, rules: GradingRules) -> GradingScale:
        scale = await self._session.scalar(
            select(GradingScale).where(GradingScale.id == scale_id).with_for_update()
        )
        metadata = await self._session.get(GradingScaleVersion, scale_id)
        if scale is None or metadata is not None and metadata.archived:
            raise ApiError(409, "grading_scale_unavailable", "Шаблон отсутствует или архивирован")
        try:
            values = [float(value) for value in scale.values]
            if not all(isfinite(value) for value in values) or (
                rules.script_hash == WEIGHTED_SCRIPT and not all(0 <= value <= 10 for value in values)
            ):
                raise ValueError
        except ValueError as exc:
            raise ApiError(
                409, "grading_scale_unsupported", "Шаблон не совместим с числовым вариантом БРС"
            ) from exc
        grades = await self._session.scalars(select(Grade.value).where(Grade.offering_id == offering.id))
        if any(value not in scale.values for value in grades):
            raise ApiError(409, "grading_scale_incompatible", "Существующие оценки несовместимы с версией")
        return scale

    async def read(self, user: User, offering_id: UUID) -> OfferingSchemeResponse:
        """Показать применимую схему в J14/D09 области и только разрешённую историю настроек."""
        manager = (
            bool(set(user.roles) & {"program_head", "department_staff"})
            and offering_id in user.managed_offering_ids
        )
        if manager:
            target = await self._session.get(Offering, offering_id)
            if target is None:
                raise ApiError(403, "insufficient_scope", "Нет доступа к схеме")
            for kind, identifier in (("offering", str(offering_id)), ("group", target.group_id)):
                if not await self._access.has_access(user.id, kind, identifier, "read"):
                    raise ApiError(403, "insufficient_scope", "Нет ресурсного права чтения схемы")
            scope = JournalReadScope(
                unrestricted=True,
                offering_ids=frozenset({offering_id}),
                offering_groups=frozenset({(offering_id, target.group_id)}),
            )
        else:
            scope = await JournalReadAccess(self._session, self._access).authorize(user, offering_id)
        offering = await self._session.scalar(
            select(Offering).where(Offering.id == offering_id, scope.offering_predicate())
        )
        if offering is None:
            raise ApiError(403, "insufficient_scope", "Нет доступа к схеме")
        checked = await GradingRuleRepository(self._session).read_source(offering)
        binding = await self._session.get(OfferingGradingBinding, offering_id)
        query = select(OfferingGradingRevision).where(OfferingGradingRevision.offering_id == offering_id)
        can_manage_read = (
            manager
            or bool(set(user.roles) & {"methodist", "admin"})
            or (
                "teacher" in user.roles
                and user.id == str(offering.teacher_id)
                and await assignment_is_active(self._session, offering.id)
            )
        )
        if not can_manage_read:
            query = query.where(
                OfferingGradingRevision.id == (binding.active_revision_id if binding else None)
            )
        rows = (await self._session.scalars(query.order_by(OfferingGradingRevision.version))).all()
        responses = []
        for row in rows:
            rules = GradingRules.model_validate(row.payload)
            responses.append(
                SchemeRevisionResponse(
                    id=row.id,
                    offering_id=offering_id,
                    version=row.version,
                    scale_id=row.scale_id,
                    status=row.status,
                    source_revision=row.source_revision,
                    active=binding is not None and binding.active_revision_id == row.id,
                    weights=_weights(rules),
                    script_hash=rules.script_hash,
                    created_at=row.created_at,
                    source_controls=tuple(e for e in rules.events if e.kind == "action")
                    if can_manage_read
                    else (),
                    local_controls=rules.local_controls,
                    archived_controls=rules.archived_controls,
                    control_labels=rules.control_labels,
                )
            )
        effective = await GradingRuleRepository(self._session).read(offering)
        return OfferingSchemeResponse(
            offering_id=offering_id,
            scale_id=offering.grading_scale_id,
            source_revision=checked.revision if checked else None,
            rules=effective.rules if effective else None,
            revisions=responses,
        )

    async def assign(self, user: User, offering_id: UUID, data: SchemeAssign) -> UUID:
        """Выбрать шаблон в draft без неявного применения и изменения существующих привязок."""
        async with self._session.begin():
            offering = await self._write(user, offering_id, "assign", teacher=True)
            checked = await GradingRuleRepository(self._session).read_source(offering)
            if checked is None:
                raise ApiError(503, "brs_rules_unavailable", "Сначала нужны проверенные исходные правила")
            await self._scale(offering, data.scale_id, checked.rules)
            latest = await self._latest(offering_id)
            before = {"rules": latest.payload.copy(), "scale_id": str(latest.scale_id)} if latest else None
            if latest is not None and latest.status in {"review", "approved", "applied"}:
                raise ApiError(409, "grading_revision_locked", "Сначала отзовите согласование редакции")
            now, actor = datetime.now(UTC), grade_actor_id(user)
            if latest is not None and latest.status == "draft":
                if latest.source_revision == checked.revision:
                    if latest.scale_id == data.scale_id:
                        return latest.id
                else:
                    # При обновлении основы нужно заново сверить состав и веса работ.
                    current = await GradingRuleRepository(self._session).read(offering)
                    if current is not None:
                        _check_source_links(current.rules, checked.rules)
                    latest.payload = _rebase_draft(latest, checked.rules).model_dump(mode="json")
                    latest.source_revision = checked.revision
                latest.scale_id = data.scale_id
                latest.edited_by = actor
                revision = latest
            else:
                revision = OfferingGradingRevision(
                    id=uuid4(),
                    offering_id=offering_id,
                    version=latest.version + 1 if latest else 1,
                    scale_id=data.scale_id,
                    status="draft",
                    payload=checked.rules.model_dump(mode="json"),
                    source_revision=checked.revision,
                    created_by=actor,
                    edited_by=actor,
                    approved_by=None,
                    created_at=now,
                    reason=None,
                )
                self._session.add(revision)
            if await self._session.get(OfferingGradingBinding, offering_id) is None:
                self._session.add(OfferingGradingBinding(offering_id=offering_id, active_revision_id=None))
            self._audit(
                user,
                offering,
                revision.id,
                "assigned",
                {"scale_id": str(data.scale_id), "rules": revision.payload},
                before=before,
            )
            await self._session.flush()
            return revision.id

    async def templates(self, user: User, offering_id: UUID) -> list[ScaleSchema]:
        """Получить доступные шаблоны после проверки дисциплины и каждого права scale:read."""
        await self.read(user, offering_id)
        candidates = await self._session.scalars(
            select(GradingScale.id)
            .outerjoin(GradingScaleVersion, GradingScaleVersion.scale_id == GradingScale.id)
            .where(or_(GradingScaleVersion.archived.is_(None), GradingScaleVersion.archived.is_(False)))
        )
        allowed = []
        for identifier in candidates:
            if await self._access.has_access(user.id, "grading_scale", str(identifier), "read"):
                allowed.append(identifier)
        return [
            ScaleSchema.model_validate(scale)
            for scale in await self._session.scalars(
                select(GradingScale).where(GradingScale.id.in_(allowed)).order_by(GradingScale.id)
            )
        ]

    async def edit(self, user: User, offering_id: UUID, data: SchemeWeights) -> UUID:
        """Изменить только draft веса/ЭК без подмены source identity или скрипта."""
        async with self._session.begin():
            offering = await self._write(user, offering_id, "write", teacher=True)
            revision = await self._latest(offering_id)
            if revision is None or await self._session.get(OfferingGradingBinding, offering_id) is None:
                raise ApiError(409, "grading_scheme_unassigned", "Сначала назначьте схему")
            if revision.status != "draft":
                if revision.status in {"applied", "approved", "review"}:
                    raise ApiError(409, "grading_revision_locked", "Сначала отзовите согласование редакции")
                if revision.status not in {"returned", "recalled"}:
                    raise ApiError(409, "grading_revision_locked", "Редакция не является черновиком")
                revision = OfferingGradingRevision(
                    id=uuid4(),
                    offering_id=offering_id,
                    version=revision.version + 1,
                    scale_id=revision.scale_id,
                    status="draft",
                    payload=revision.payload.copy(),
                    source_revision=revision.source_revision,
                    created_by=grade_actor_id(user),
                    edited_by=grade_actor_id(user),
                    approved_by=None,
                    created_at=datetime.now(UTC),
                    reason=None,
                )
                checked = await GradingRuleRepository(self._session).read_source(offering)
                if checked is None:
                    raise ApiError(503, "brs_rules_unavailable", "Исходные правила недоступны")
                revision.payload, revision.source_revision = (
                    checked.rules.model_dump(mode="json"),
                    checked.revision,
                )
                self._session.add(revision)
            rules = GradingRules.model_validate(revision.payload)
            before = revision.payload.copy()
            actions = {
                event.source_event_guid
                for event in rules.events
                if event.kind == "action" and event.source_event_guid not in rules.archived_controls
            }
            actions.update(event.id for event in rules.local_controls if not event.archived)
            if rules.script_hash != WEIGHTED_SCRIPT or set(data.event_weights) != actions:
                raise ApiError(
                    400, "validation_error", "Вариант или полный состав ЭК не соответствует исходной схеме"
                )
            coefficients = rules.coefficients.model_copy(
                update=data.model_dump(exclude={"event_weights"})
                | {
                    "owners": dict.fromkeys(
                        data.model_dump(exclude={"event_weights"}), f"local:{revision.id}"
                    )
                }
            )
            events = tuple(
                event.model_copy(
                    update={
                        "weight": data.event_weights[event.source_event_guid],
                        "weight_owner_id": f"local:{revision.id}",
                    }
                )
                if event.kind == "action" and event.source_event_guid not in rules.archived_controls
                else event
                for event in rules.events
            )
            rules = rules.model_copy(
                update={
                    "coefficients": coefficients,
                    "events": events,
                    "origin": "local_draft",
                    "local_revision_id": revision.id,
                    "local_controls": tuple(
                        e.model_copy(update={"weight": data.event_weights[e.id], "archived": e.archived})
                        if not e.archived
                        else e
                        for e in rules.local_controls
                    ),
                }
            )
            revision.payload, revision.edited_by = rules.model_dump(mode="json"), grade_actor_id(user)
            self._audit(
                user,
                offering,
                revision.id,
                "edited",
                {"version": revision.version, "rules": revision.payload},
                before={"rules": before},
            )
            await self._session.flush()
            return revision.id

    async def transition(self, user: User, offering_id: UUID, action: str, data: SchemeAction) -> UUID:
        """Проверить отдельное полномочие, актуальную редакцию и инварианты перехода."""
        async with self._session.begin():
            offering = await self._write(user, offering_id, action, teacher=action == "submit")
            revision = await self._latest(offering_id)
            if revision is None or revision.id != data.revision_id:
                raise ApiError(409, "grading_revision_stale", "Нужна текущая явно выбранная редакция")
            expected = {"submit": "draft", "approve": "review", "return": "review", "apply": "approved"}
            if action not in expected or revision.status != expected[action]:
                raise ApiError(409, "grading_revision_locked", "Переход из текущего состояния недопустим")
            rules = GradingRules.model_validate(revision.payload)
            before = {"status": revision.status, "rules": revision.payload.copy()}
            actor = grade_actor_id(user)
            result_id = revision.id
            checked = await GradingRuleRepository(self._session).read_source(offering)
            if checked is None or checked.revision != revision.source_revision:
                raise ApiError(
                    409, "grading_source_changed", "Исходные правила изменились; нужна новая draft-редакция"
                )
            if action in {"submit", "approve", "apply"}:
                weights = _weights(rules)
                if rules.script_hash == WEIGHTED_SCRIPT and weights is None:
                    raise ApiError(409, "grading_weights_incomplete", "Не заданы все коэффициенты и веса ЭК")
                if weights is not None:
                    # Source acceptance последовательно складывает ЭК, итоговый, посещаемость, ответы.
                    total = 0.0
                    for event_weight in weights.event_weights.values():
                        total += event_weight
                    for coefficient in (
                        weights.control_action_weight,
                        weights.attendance_weight,
                        weights.answer_weight,
                    ):
                        total += coefficient
                    elements = (
                        len(weights.event_weights)
                        + int(weights.answer_weight > 0)
                        + int(weights.attendance_weight > 0)
                    )
                    if total != 100 or elements > 8:
                        raise ApiError(
                            409,
                            "grading_weights_invalid",
                            "Сумма весов должна быть 100, число текущих ЭК не более восьми",
                        )
                await self._scale(offering, revision.scale_id, rules)
            if action in {"approve", "return"} and actor in {revision.created_by, revision.edited_by}:
                raise ApiError(
                    403,
                    "self_approval_forbidden",
                    "Автор или последний редактор не согласует и не возвращает свою редакцию",
                )
            if action == "approve":
                if actor in {revision.created_by, revision.edited_by}:
                    raise ApiError(
                        403,
                        "self_approval_forbidden",
                        "Автор или последний редактор не согласует свою редакцию",
                    )
                revision.status, revision.approved_by = "approved", actor
            elif action == "return":
                reason = (data.reason or "").strip()
                if not reason:
                    raise ApiError(400, "validation_error", "Нужна причина возврата")
                revision.status, revision.reason = "returned", reason
                draft = OfferingGradingRevision(
                    id=uuid4(),
                    offering_id=offering_id,
                    version=revision.version + 1,
                    scale_id=revision.scale_id,
                    status="draft",
                    payload=revision.payload.copy(),
                    source_revision=revision.source_revision,
                    created_by=revision.created_by,
                    edited_by=revision.edited_by,
                    approved_by=None,
                    created_at=datetime.now(UTC),
                    reason=reason,
                )
                self._session.add(draft)
                result_id = draft.id
            elif action == "submit":
                revision.status = "review"
            else:
                binding = await self._session.get(OfferingGradingBinding, offering_id)
                if binding is None:
                    raise ApiError(409, "grading_scheme_unassigned", "Привязка схемы отсутствует")
                current = await GradingRuleRepository(self._session).read(offering)
                if current is not None:
                    _check_source_links(current.rules, rules)
                rules = rules.model_copy(
                    update={"origin": "local_approved", "local_revision_id": revision.id}
                )
                enrolled = set(
                    (
                        await self._session.scalars(
                            select(JournalStudent.id).where(JournalStudent.group_id == offering.group_id)
                        )
                    ).all()
                )
                grade_students = await self._session.scalars(
                    select(Grade.student_id).where(
                        Grade.offering_id == offering_id, Grade.deleted_at.is_(None)
                    )
                )
                if any(identifier not in enrolled for identifier in grade_students):
                    raise ApiError(
                        409,
                        "grading_data_incompatible",
                        "Есть действующая оценка вне подтверждённого контингента",
                    )
                scope = JournalReadScope(
                    unrestricted=True,
                    offering_ids=frozenset({offering_id}),
                    offering_groups=frozenset({(offering_id, offering.group_id)}),
                )
                inputs = await JournalSummaryRepository(self._session).read(scope, offering_id)
                scale = await self._session.get(GradingScale, revision.scale_id)
                try:
                    await TandemSummaryCalculation().calculate(
                        replace(
                            inputs,
                            rules=CheckedRules(rules, rule_revision(rules), datetime.now(UTC)),
                            grading_scale=ScaleSchema.model_validate(scale),
                        )
                    )
                except ApiError as exc:
                    raise ApiError(
                        409,
                        "grading_data_incompatible",
                        "Текущие оценки или связи несовместимы с расчётными правилами",
                    ) from exc
                await GradingRuleRepository(self._session).save(offering, rules)
                for scale_identifier, origin in (
                    (offering.grading_scale_id, "previous_active"),
                    (revision.scale_id, "local_applied"),
                ):
                    if (
                        scale_identifier is not None
                        and await self._session.get(
                            AppliedGradingScaleHistory, (offering_id, scale_identifier)
                        )
                        is None
                    ):
                        self._session.add(
                            AppliedGradingScaleHistory(
                                offering_id=offering_id,
                                scale_id=scale_identifier,
                                origin=origin,
                                recorded_at=datetime.now(UTC),
                            )
                        )
                offering.grading_scale_id, binding.active_revision_id, revision.status = (
                    revision.scale_id,
                    revision.id,
                    "applied",
                )
                await publish(
                    self._session,
                    GRADING_SCHEME_APPLIED,
                    str(offering_id),
                    {
                        "offering_id": str(offering_id),
                        "revision_id": str(revision.id),
                        "rules": rules.model_dump(mode="json"),
                    },
                )
            self._audit(
                user,
                offering,
                revision.id,
                action,
                {
                    "version": revision.version,
                    "reason": data.reason,
                    "status": revision.status,
                    "rules": revision.payload,
                },
                before=before,
            )
            await self._session.flush()
            return result_id

    async def recall(self, user: User, offering_id: UUID, data: SchemeAction) -> UUID:
        """Отозвать согласование с историей, сохранив применённую формулу до нового apply."""
        async with self._session.begin():
            offering = await self._write(user, offering_id, "recall", teacher=False)
            revision = await self._latest(offering_id)
            if revision is None or revision.id != data.revision_id:
                raise ApiError(409, "grading_revision_stale", "Нужна текущая редакция")
            if revision.status not in {"review", "approved", "applied"}:
                raise ApiError(409, "grading_revision_locked", "Согласование этой редакции нельзя отозвать")
            reason = (data.reason or "").strip()
            if not reason:
                raise ApiError(400, "validation_error", "Нужна причина отзыва согласования")
            before = {"status": revision.status, "rules": revision.payload.copy()}
            revision.status = "recalled"
            draft = OfferingGradingRevision(
                id=uuid4(),
                offering_id=offering_id,
                version=revision.version + 1,
                scale_id=revision.scale_id,
                status="draft",
                payload=revision.payload.copy(),
                source_revision=revision.source_revision,
                created_by=grade_actor_id(user),
                edited_by=grade_actor_id(user),
                approved_by=None,
                created_at=datetime.now(UTC),
                reason=reason,
            )
            self._session.add(draft)
            self._audit(
                user,
                offering,
                revision.id,
                "recalled",
                {"reason": reason, "draft_id": str(draft.id), "status": revision.status},
                before=before,
            )
            await self._session.flush()
            return draft.id

    async def unlink(self, user: User, offering_id: UUID, *, delete: bool = False) -> None:
        """Отвязать или удалить только неиспользованный draft, сохраняя исторические редакции."""
        async with self._session.begin():
            offering = await self._write(user, offering_id, "delete" if delete else "unlink", teacher=False)
            revision = await self._latest(offering_id)
            if revision is None or revision.status != "draft":
                raise ApiError(409, "grading_revision_locked", "Можно отвязать только draft")
            used = await self._session.scalar(
                select(Grade.id).where(Grade.offering_id == offering_id).limit(1)
            )
            attended = await self._session.scalar(
                select(Attendance.id)
                .join(Lesson, Lesson.id == Attendance.lesson_id)
                .where(Lesson.offering_id == offering_id)
                .limit(1)
            )
            statement = await self._session.scalar(
                select(Statement.id).where(Statement.offering_id == offering_id).limit(1)
            )
            binding = await self._session.get(OfferingGradingBinding, offering_id)
            if (
                used is not None
                or attended is not None
                or statement is not None
                or (binding and binding.active_revision_id)
            ):
                raise ApiError(
                    409,
                    "grading_scheme_in_use",
                    "Есть оценки, посещаемость, ведомость или применённая версия",
                )
            if binding is not None:
                await self._session.delete(binding)
                await self._session.flush()
            self._audit(
                user,
                offering,
                revision.id,
                "deleted" if delete else "unlinked",
                {"version": revision.version},
            )
            if delete:
                await self._session.delete(revision)
            else:
                revision.status = "returned"
