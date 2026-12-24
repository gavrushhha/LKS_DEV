"""Серверная область чтения и операции над электронной ведомостью."""

import asyncio
import json
import secrets
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID, uuid4

from pydantic import ValidationError

from app.core.deps import User, grade_actor_id
from app.core.errors import ApiError
from app.domain.statement_workflow import SOURCE_STATES, statement_state
from app.integrations.access import AccessClient
from app.integrations.statement_contracts import (
    StatementFiles,
    StatementPolicy,
    StatementRating,
    StatementSource,
)
from app.models.journal import Offering
from app.models.statement_support import StatementFile
from app.repositories.statement_repository import StatementRepository, statement_snapshot
from app.repositories.teaching import assignment_is_active
from app.schemas.statements import (
    SourceStatement,
    StatementAction,
    StatementExportRequest,
    StatementFileResponse,
    StatementImport,
    StatementListItem,
    StatementMutation,
    StatementPage,
    StatementResponse,
    StatementRevisionAction,
    StatementRevisionRequest,
    StatementVersionInfo,
)
from app.services.statement_export import render_statement


def require_statement_role(user: User, *, write: bool = False) -> None:
    """Проверить наличие самостоятельной роли ведомостей по матрице."""
    roles = {"teacher", "methodist", "admin"} | (set() if write else {"curator"})
    if not set(user.roles) & roles:
        raise ApiError(403, "insufficient_scope", "Нет прав на ведомости")


class StatementService:
    """Операции ведомостей с авторизацией до подсчёта, пагинации и файлов."""

    def __init__(
        self,
        repository: StatementRepository,
        access: AccessClient,
        source: StatementSource,
        policy: StatementPolicy,
        rating: StatementRating,
        files: StatementFiles,
    ) -> None:
        """Принять из DI репозиторий и заменяемые внешние контракты."""
        self._repository, self._access, self._source = repository, access, source
        self._policy, self._rating, self._files = policy, rating, files

    async def _authorize(
        self, user: User, snapshot: SourceStatement, offering: Offering, *, write: bool = False
    ) -> None:
        require_statement_role(user, write=write)
        roles = set(user.roles)
        privileged = bool(roles & {"methodist", "admin"})
        own = (
            "teacher" in roles
            and user.id == str(offering.teacher_id)
            and await assignment_is_active(self._repository.session, offering.id)
        )
        groups = {row.group_id for row in snapshot.rows} | {offering.group_id}
        curator = "curator" in roles and groups <= set(user.schedule_group_ids)
        # Частичное совпадение группы не открывает общую ведомость других групп.
        if not privileged and not own and (write or not curator):
            raise ApiError(403, "insufficient_scope", "Нет доступа к ведомости")
        action = "write" if write else "read"
        if not await self._access.has_access(user.id, "offering", str(offering.id), action):
            raise ApiError(403, "insufficient_scope", "Нет доступа к дисциплине")
        for group in sorted(groups):
            if not await self._access.has_access(user.id, "group", group, action):
                raise ApiError(403, "insufficient_scope", "Нет доступа к группе ведомости")

    async def get(self, user: User, statement_id: UUID) -> StatementResponse:
        """Прочитать сохранённую карточку без зависимости от текущего расчёта БРС."""
        require_statement_role(user)
        async with self._repository.session.begin():
            record = await self._repository.get(statement_id)
            snapshot = statement_snapshot(record)
            offering = await self._repository.offering(record.offering_id)
            await self._authorize(user, snapshot, offering)
            return snapshot

    async def page(
        self, user: User, source_status: str | None, cursor: UUID | None, limit: int
    ) -> StatementPage:
        """Отфильтровать права на сервере до total и стабильной пагинации по UUID."""
        require_statement_role(user)
        allowed = []
        async with self._repository.session.begin():
            for record, offering in await self._repository.candidates(user, source_status):
                snapshot = statement_snapshot(record)
                try:
                    await self._authorize(user, snapshot, offering)
                except ApiError as exc:
                    if exc.status_code != 403:
                        raise
                else:
                    allowed.append(snapshot)
        candidates = [s for s in allowed if cursor is None or s.id.int > cursor.int]
        page = candidates[:limit]
        return StatementPage(
            items=[StatementListItem.model_validate(s.model_dump()) for s in page],
            total=len(allowed),
            next_cursor=str(page[-1].id) if len(candidates) > limit else None,
        )

    async def prepare(self, user: User, request: StatementImport, key: UUID) -> StatementResponse:
        """Подготовить или повторить результат с актуальной авторизацией и суточным ключом."""
        require_statement_role(user, write=True)
        actor_id = grade_actor_id(user)
        fingerprint = sha256(
            json.dumps(request.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        async with self._repository.session.begin():
            reservation, reserved = await self._repository.reserve_import(
                key, actor_id, fingerprint, datetime.now(UTC)
            )
            if not reserved:
                result = StatementResponse.model_validate(reservation.result)
                current = await self._repository.get(result.id)
                offering = await self._repository.offering(current.offering_id, lock=True)
                current = await self._repository.get(result.id)
                await self._authorize(user, statement_snapshot(current), offering, write=True)
                await self._authorize(user, result, offering, write=True)
                if reservation.request_hash != fingerprint:
                    raise ApiError(409, "idempotency_conflict", "Ключ уже использован для другого запроса")
                return result
            await self._repository.lock_source(request.source_guid)
            snapshot = await self._source.get(request.source_guid, session=self._repository.session)
            try:
                snapshot = SourceStatement.model_validate(
                    snapshot.model_dump()
                    | {
                        "source_identity_hash": snapshot.source_identity_hash,
                        "signature_observed": snapshot.signature_observed,
                        "unobserved_fields": snapshot.unobserved_fields,
                        "rows": [
                            row.model_dump() | {"unobserved_fields": row.unobserved_fields}
                            for row in snapshot.rows
                        ],
                    }
                )
            except ValidationError as exc:
                raise ApiError(
                    503, "statement_source_invalid", "Источник вернул некорректную ведомость"
                ) from exc
            if snapshot.source_guid != request.source_guid or snapshot.version != request.revision:
                raise ApiError(
                    409, "statement_revision_conflict", "Идентичность или версия источника изменилась"
                )
            offering = await self._repository.offering(snapshot.offering_id, lock=True)
            if offering.period_id != snapshot.period_id:
                raise ApiError(
                    409, "statement_period_conflict", "Период источника не совпадает с дисциплиной"
                )
            await self._authorize(user, snapshot, offering, write=True)
            if snapshot.source_status not in SOURCE_STATES:
                existing = await self._repository.find_source(snapshot.source_guid)
                if existing is not None and (existing.offering_id, existing.period_id, existing.version) == (
                    snapshot.offering_id,
                    snapshot.period_id,
                    snapshot.version,
                ):
                    await self._authorize(user, statement_snapshot(existing), offering, write=True)
            record = await self._repository.save(snapshot, actor_id, imported=True)
            result = statement_snapshot(record)
            reservation.result = result.model_dump(mode="json")
            await self._repository.session.flush()
            return result

    async def mutate(
        self, user: User, statement_id: UUID, action: StatementAction, request: StatementMutation
    ) -> StatementResponse:
        """Разделить заполнение, рейтинг, фиксацию, подпись и закрытие без выдуманного графа."""
        require_statement_role(user, write=True)
        async with self._repository.session.begin():
            record = await self._repository.get(statement_id)
            offering = await self._repository.offering(record.offering_id, lock=True)
            # Повторное чтение после ожидания общей блокировки видит новый статус.
            record = await self._repository.get(statement_id)
            current = SourceStatement.model_validate(
                statement_snapshot(record).model_dump(exclude={"id", "imported_at"})
                | {"source_identity_hash": record.source_identity_hash}
            )
            await self._authorize(user, current, offering, write=True)
            if action == "close" and not set(user.roles) & {"methodist", "admin"}:
                raise ApiError(403, "insufficient_scope", "Нет прав на закрытие ведомости")
            if action == "close" and "admin" not in user.roles:
                await self._require_office_grant(user, current, offering, "statement_close")
            if current.closed_at is not None or record.status == "closed":
                if action == "close":
                    raise ApiError(409, "statement_already_closed", "Ведомость уже закрыта")
                raise ApiError(403, "statement_closed", "Ведомость закрыта")
            if action in {"fill", "refresh_rating"} and await self._repository.period_closed(
                current.offering_id, current.period_id
            ):
                raise ApiError(403, "statement_closed", "Учебный период закрыт")
            if (
                request.workflow_revision is not None
                and request.workflow_revision != current.workflow_revision
            ):
                raise ApiError(409, "statement_revision_conflict", "Локальная редакция изменилась")
            if request.revision != current.version:
                raise ApiError(409, "statement_revision_conflict", "Версия ведомости изменилась")
            stage = statement_state(
                current.source_status,
                workflow_state=current.workflow_state,
                fixed_at=current.fixed_at,
                signed_at=current.signed_at,
                signature_stub=current.signature_stub,
                closed_at=current.closed_at,
            )
            fixed, signed = stage in {"formed", "signed", "closed"}, stage in {"signed", "closed"}
            if action in {"fill", "refresh_rating", "submit"} and (fixed or signed):
                raise ApiError(403, "statement_closed", "После фиксации изменения требуют возврата через УО")
            if current.source_status not in SOURCE_STATES:
                raise ApiError(503, "statement_state_unavailable", "Код стадии источника не поддерживается")
            if action in {"fill", "refresh_rating", "submit"} and stage != "draft":
                raise ApiError(503, "statement_state_unavailable", "Черновик источника не сопоставлен")
            if action == "fill":
                await self._repository.validate_fill(offering, request)
            # Предметная политика и grants поступают из общей точки сборки.
            own_teacher = (
                "teacher" in user.roles
                and str(offering.teacher_id) == user.id
                and await assignment_is_active(self._repository.session, offering.id)
            )
            office_action = None
            if "admin" not in user.roles:
                if action in {"submit", "sign"} and not own_teacher:
                    office_action = "statement_" + action
            if office_action:
                await self._require_office_grant(user, current, offering, office_action)
            decision = await self._policy.apply(
                user, current.model_copy(deep=True), action, request.model_copy(deep=True)
            )
            snapshot = self._validate_decision(current, decision.snapshot)
            if action == "refresh_rating":
                snapshot = self._validate_decision(
                    current,
                    await self._rating.refresh(
                        snapshot.model_copy(deep=True), session=self._repository.session
                    ),
                )
            if action in {"sign", "close"} and snapshot.rows != current.rows:
                raise ApiError(503, "statement_policy_invalid", "После фиксации строки ведомости неизменяемы")
            if action == "sign" and not fixed:
                raise ApiError(503, "statement_policy_invalid", "Подпись требует предыдущей фиксации")
            next_stage = statement_state(
                snapshot.source_status,
                workflow_state=snapshot.workflow_state,
                fixed_at=snapshot.fixed_at,
                signed_at=snapshot.signed_at,
                signature_stub=snapshot.signature_stub,
                closed_at=snapshot.closed_at,
            )
            if action != "close" and (snapshot.closed_at != current.closed_at or next_stage == "closed"):
                raise ApiError(503, "statement_policy_invalid", "Закрытие требует отдельного действия")
            if action == "close" and (snapshot.closed_at is None or not signed):
                raise ApiError(503, "statement_policy_invalid", "Закрытие требует подписанной ведомости")
            event_type = decision.event_type
            if (
                event_type not in {None, "statement.formed", "statement.closed"}
                or (action != "close" and event_type == "statement.closed")
                or (action == "close" and event_type not in {None, "statement.closed"})
            ):
                raise ApiError(503, "statement_policy_invalid", "Событие не соответствует действию")
            if action == "close":
                event_type = "statement.closed"
            await self._authorize(user, snapshot, offering, write=True)
            saved = await self._repository.save(
                snapshot,
                grade_actor_id(user),
                imported=False,
                event_type=event_type,
                reason=request.reason,
                action=action,
            )
            return statement_snapshot(saved)

    async def _require_office_grant(
        self, user: User, current: SourceStatement, offering: Offering, action: str
    ) -> None:
        """Проверить отдельное полномочие УО до ответа о текущем состоянии."""
        if "methodist" not in user.roles:
            raise ApiError(403, "insufficient_scope", "Нет полномочия учебного офиса")
        scopes = [("offering", str(offering.id))] + [
            ("group", group) for group in sorted({offering.group_id} | {row.group_id for row in current.rows})
        ]
        for kind, identifier in scopes:
            if not await self._access.has_access(user.id, kind, identifier, action):
                raise ApiError(403, "insufficient_scope", "Нет отдельного полномочия УО в области ведомости")

    async def revise(
        self,
        user: User,
        statement_id: UUID,
        action: StatementRevisionAction,
        request: StatementRevisionRequest,
    ) -> StatementResponse:
        """Выполнить подтверждённое действие УО с архивом и обязательной причиной."""
        require_statement_role(user, write=True)
        async with self._repository.session.begin():
            record = await self._repository.get(statement_id)
            offering = await self._repository.offering(record.offering_id, lock=True)
            record = await self._repository.get(statement_id)
            current = SourceStatement.model_validate(
                statement_snapshot(record).model_dump(exclude={"id", "imported_at"})
                | {"source_identity_hash": record.source_identity_hash}
            )
            await self._authorize(user, current, offering, write=True)
            if current.source_status not in SOURCE_STATES:
                raise ApiError(503, "statement_state_unavailable", "Код стадии источника не поддерживается")
            if request.revision != current.version or request.workflow_revision != current.workflow_revision:
                raise ApiError(409, "statement_revision_conflict", "Редакция ведомости изменилась")
            if not set(user.roles) & {"methodist", "admin"}:
                raise ApiError(403, "insufficient_scope", "Нет полномочий учебного офиса")
            for kind, identifier in [("offering", str(offering.id))] + [
                ("group", group)
                for group in sorted({offering.group_id} | {row.group_id for row in current.rows})
            ]:
                if not await self._access.has_access(user.id, kind, identifier, "statement_" + action):
                    raise ApiError(
                        403, "insufficient_scope", "Нет отдельного полномочия УО в области ведомости"
                    )
            decision = await self._policy.revise(user, current.model_copy(deep=True), action, request)
            snapshot = self._validate_decision(current, decision.snapshot)
            if action == "reopen":
                await self._repository.open_period(
                    current.offering_id, current.period_id, grade_actor_id(user), request.reason
                )
            saved = await self._repository.save(
                snapshot, grade_actor_id(user), imported=False, action=action, reason=request.reason
            )
            return statement_snapshot(saved)

    async def version(self, user: User, statement_id: UUID, revision: int) -> StatementResponse:
        """Проверить текущую и архивную область перед выдачей снимка редакции."""
        require_statement_role(user)
        async with self._repository.session.begin():
            record = await self._repository.get(statement_id)
            offering = await self._repository.offering(record.offering_id)
            current = statement_snapshot(record)
            await self._authorize(user, current, offering)
            snapshot = (
                current
                if revision == record.workflow_revision
                else StatementResponse.model_validate(
                    (await self._repository.revision(statement_id, revision)).snapshot
                )
            )
            await self._authorize(user, snapshot, offering)
            return snapshot

    async def versions(self, user: User, statement_id: UUID) -> list[StatementVersionInfo]:
        """Показать только доступные пользователю текущую и архивные редакции."""
        require_statement_role(user)
        result = []
        async with self._repository.session.begin():
            record = await self._repository.get(statement_id)
            offering = await self._repository.offering(record.offering_id)
            current = statement_snapshot(record)
            await self._authorize(user, current, offering)
            result.append(
                StatementVersionInfo(
                    workflow_revision=current.workflow_revision,
                    workflow_state=record.status,
                    archived=False,
                    action="current",
                    created_at=current.imported_at,
                )
            )
            for archived in await self._repository.revisions(statement_id):
                snapshot = StatementResponse.model_validate(archived.snapshot)
                try:
                    await self._authorize(user, snapshot, offering)
                except ApiError as exc:
                    if exc.status_code == 403:
                        continue
                    raise
                result.append(
                    StatementVersionInfo(
                        workflow_revision=archived.revision,
                        workflow_state=statement_state(
                            snapshot.source_status,
                            workflow_state=snapshot.workflow_state,
                            fixed_at=snapshot.fixed_at,
                            signed_at=snapshot.signed_at,
                            signature_stub=snapshot.signature_stub,
                            closed_at=snapshot.closed_at,
                        ),
                        archived=True,
                        action=archived.action,
                        created_at=archived.created_at,
                        reason=archived.reason,
                    )
                )
        return result

    async def export_version(self, user: User, statement_id: UUID, revision: int, extension: str) -> bytes:
        """Отрендерить точный архивный снимок после актуальной авторизации."""
        snapshot = await self.version(user, statement_id, revision)
        content, media_type = await asyncio.to_thread(render_statement, snapshot, extension)
        await self._files.put(
            f"statements/{snapshot.id}/revisions/{revision}/{sha256(content).hexdigest()}.{extension}",
            content,
            media_type,
        )
        return content

    @staticmethod
    def _validate_decision(current: SourceStatement, candidate: SourceStatement) -> SourceStatement:
        """Сравнить результат с независимым исходным снимком, включая состав строк."""
        try:
            snapshot = SourceStatement.model_validate(
                candidate.model_dump() | {"source_identity_hash": candidate.source_identity_hash}
            )
        except ValidationError as exc:
            raise ApiError(503, "statement_policy_invalid", "Адаптер вернул некорректные данные") from exc

        def identity(value: SourceStatement) -> tuple[object, ...]:
            return (
                value.source_guid,
                value.source_identity_hash,
                value.offering_id,
                value.period_id,
                value.kind,
                value.version,
                tuple((r.source_slot_id, r.student_id, r.group_id, r.student_name) for r in value.rows),
            )

        if identity(snapshot) != identity(current):
            raise ApiError(503, "statement_policy_invalid", "Адаптер изменил идентичность или версию")
        return snapshot

    async def export(self, user: User, statement_id: UUID, extension: str) -> bytes:
        """Авторизовать каждую бинарную выдачу и отрендерить сохранённые данные."""
        snapshot = await self.get(user, statement_id)
        content, media_type = await asyncio.to_thread(render_statement, snapshot, extension)
        await self._files.put(
            f"statements/{snapshot.id}/{snapshot.version}/{sha256(content).hexdigest()}.{extension}",
            content,
            media_type,
        )
        return content

    async def create_file(
        self, user: User, statement_id: UUID, request: StatementExportRequest
    ) -> StatementFileResponse:
        """Сохранить файл разрешённой редакции и выдать отдельную files-ссылку на 900 секунд."""
        snapshot = (
            await self.version(user, statement_id, request.workflow_revision)
            if request.workflow_revision is not None
            else await self.get(user, statement_id)
        )
        content, media_type = await asyncio.to_thread(render_statement, snapshot, request.format)
        digest, identifier, token = sha256(content).hexdigest(), uuid4(), secrets.token_urlsafe(32)
        object_key = (
            f"statements/{statement_id}/revisions/{snapshot.workflow_revision}/{digest}.{request.format}"
        )
        await self._files.put(object_key, content, media_type)
        # Подтверждение чтением не позволяет выдать ссылку на неполный/неверный объект.
        stored = await self._files.get(object_key)
        if sha256(stored).hexdigest() != digest or len(stored) != len(content):
            raise ApiError(503, "statement_file_integrity", "Сохранённый файл не прошёл проверку")
        now = datetime.now(UTC)
        async with self._repository.session.begin():
            offering = await self._repository.offering(snapshot.offering_id)
            await self._authorize(user, snapshot, offering)
            record = StatementFile(
                id=identifier,
                statement_id=statement_id,
                workflow_revision=snapshot.workflow_revision,
                object_key=object_key,
                media_type=media_type,
                size_bytes=len(content),
                sha256=digest,
                template_id=snapshot.template_id,
                token_hash=sha256(token.encode()).hexdigest(),
                created_at=now,
                expires_at=now + timedelta(seconds=900),
            )
            await self._repository.add_file(record)
        return StatementFileResponse(
            file_id=identifier,
            statement_id=statement_id,
            workflow_revision=snapshot.workflow_revision,
            media_type=media_type,
            size_bytes=len(content),
            sha256=digest,
            template_id=snapshot.template_id,
            expires_at=record.expires_at,
            download_url=f"/api/v1/statements/files/{identifier}?token={token}",
        )

    async def download_file(self, file_id: UUID, token: str) -> tuple[bytes, str]:
        """Применить исходный TTL capability без повторного access после выдачи ссылки."""
        async with self._repository.session.begin():
            record = await self._repository.file(file_id)
            if record is None or not secrets.compare_digest(
                record.token_hash, sha256(token.encode()).hexdigest()
            ):
                raise ApiError(404, "statement_file_not_found", "Файл не найден")
            if record.expires_at <= datetime.now(UTC):
                raise ApiError(410, "statement_file_expired", "Срок действия ссылки истёк")
            content = await self._files.get(record.object_key)
            if len(content) != record.size_bytes or sha256(content).hexdigest() != record.sha256:
                raise ApiError(503, "statement_file_integrity", "Файл не прошёл проверку целостности")
            return content, record.media_type
