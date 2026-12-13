"""Штатные разрешённые переходы и заполнение электронной ведомости."""

from datetime import UTC, datetime
from uuid import UUID

from app.core.deps import User
from app.core.errors import ApiError
from app.domain.statement_workflow import statement_state
from app.integrations.access import AccessClient
from app.integrations.statement_contracts import StatementDecision
from app.schemas.statements import (
    SourceStatement,
    StatementAction,
    StatementMutation,
    StatementRevisionAction,
    StatementRevisionRequest,
)


class StatementWorkflowPolicy:
    """Стадии из матрицы и независимые серверные grants учебного офиса."""

    def __init__(self, access: AccessClient) -> None:
        """Принять общий серверный источник ресурсных полномочий."""
        self._access = access

    async def office_grant(self, user: User, current: SourceStatement, action: str) -> None:
        """Проверить отдельное полномочие в каждой области без самовыдачи и managed fallback."""
        if not set(user.roles) & {"methodist", "admin"}:
            raise ApiError(403, "insufficient_scope", "Нет полномочия учебного офиса")
        for kind, identifier in [("offering", str(current.offering_id))] + [
            ("group", group) for group in sorted({row.group_id for row in current.rows})
        ]:
            if not await self._access.has_access(user.id, kind, identifier, action):
                raise ApiError(403, "insufficient_scope", "Нет отдельного серверного полномочия УО")

    async def apply(
        self, user: User, current: SourceStatement, action: StatementAction, data: StatementMutation
    ) -> StatementDecision:
        """Заполнить черновик либо выполнить разрешённый переход с сохранением результатов."""
        state = statement_state(
            current.source_status,
            workflow_state=current.workflow_state,
            fixed_at=current.fixed_at,
            signed_at=current.signed_at,
            signature_stub=current.signature_stub,
            closed_at=current.closed_at,
        )
        if data.values:
            raise ApiError(400, "validation_error", "Заполняйте типизированные строки ведомости")
        if action != "fill" and data.rows:
            raise ApiError(400, "validation_error", "Строки изменяются отдельным действием заполнения")
        if state not in {"draft", "formed", "signed", "closed"}:
            raise ApiError(503, "statement_state_unavailable", "Код стадии источника не поддерживается")
        if action in {"fill", "refresh_rating", "submit"} and state != "draft":
            raise ApiError(403, "statement_closed", "Результаты зафиксированы")
        now = datetime.now(UTC)
        if action == "fill":
            if not data.rows or len({row.source_slot_id for row in data.rows}) != len(data.rows):
                raise ApiError(400, "validation_error", "Нужны уникальные строки заполнения")
            changes = {row.source_slot_id: row for row in data.rows}
            if not set(changes) <= {row.source_slot_id for row in current.rows}:
                raise ApiError(400, "validation_error", "Неизвестная строка ведомости")
            rows = []
            for row in current.rows:
                patch = changes.get(row.source_slot_id)
                update = patch.model_dump(exclude={"source_slot_id"}, exclude_unset=True) if patch else {}
                if "final_points" in update:
                    update["final_points_entered"] = True
                    if row.calculation_state != "manual" and (
                        row.calculation_state == "stale" or update["final_points"] != row.calculation_points
                    ):
                        update.update(calculation_state="stale", total=None, final_mark=None)
                rows.append(row.model_copy(update=update))
            return StatementDecision(current.model_copy(update={"rows": rows, "workflow_state": "draft"}))
        if action == "refresh_rating":
            return StatementDecision(current.model_copy(update={"workflow_state": "draft"}))
        if action == "submit":
            if "teacher" not in user.roles and "admin" not in user.roles:
                await self.office_grant(user, current, "statement_submit")
            if any(row.calculation_state == "stale" for row in current.rows):
                raise ApiError(
                    409, "statement_calculation_stale", "Явно обновите расчёт после изменения баллов"
                )
            if not current.rows or any(row.final_mark is None for row in current.rows):
                raise ApiError(409, "statement_incomplete", "Заполните результаты всех строк до фиксации")
            return StatementDecision(
                current.model_copy(update={"fixed_at": now, "workflow_state": "formed"}), "statement.formed"
            )
        if action == "sign":
            confirm_source = (
                state == "signed"
                and current.signed_at is None
                and not current.signature_stub
                and current.fixed_at is not None
            )
            if state != "formed" and not confirm_source:
                raise ApiError(
                    409, "statement_transition_conflict", "Подписать можно зафиксированную ведомость"
                )
            if "teacher" not in user.roles and "admin" not in user.roles:
                await self.office_grant(user, current, "statement_sign")
            return StatementDecision(
                current.model_copy(
                    update={
                        "signed_at": now,
                        "signed_by": UUID(user.id),
                        "signature_stub": True,
                        "workflow_state": "signed",
                    }
                )
            )
        if state != "signed":
            raise ApiError(409, "statement_transition_conflict", "Закрыть можно подписанную ведомость")
        local_signature = current.signed_at is not None and (
            current.signature_stub or current.signed_by is not None
        )
        source_signature = (
            current.source_signature_confirmed
            and current.source_status == "readyClose"
            and current.fixed_at is not None
        )
        if not (local_signature or source_signature):
            raise ApiError(409, "statement_signature_required", "Стадия источника не подтверждает подпись")
        if "admin" not in user.roles:
            await self.office_grant(user, current, "statement_close")
        return StatementDecision(
            current.model_copy(update={"closed_at": now, "workflow_state": "closed"}), "statement.closed"
        )

    async def revise(
        self,
        user: User,
        current: SourceStatement,
        action: StatementRevisionAction,
        data: StatementRevisionRequest,
    ) -> StatementDecision:
        """Создать новый локальный черновик, сохранив прежнюю редакцию в архиве."""
        state = statement_state(
            current.source_status,
            workflow_state=current.workflow_state,
            fixed_at=current.fixed_at,
            signed_at=current.signed_at,
            signature_stub=current.signature_stub,
            closed_at=current.closed_at,
        )
        required = {"return": "formed", "annul": "signed", "reopen": "closed"}[action]
        if state != required:
            raise ApiError(409, "statement_transition_conflict", "Действие недоступно в текущей стадии")
        await self.office_grant(user, current, "statement_" + action)
        return StatementDecision(
            current.model_copy(
                update={
                    "workflow_state": "draft",
                    "fixed_at": None,
                    "signed_at": None,
                    "signed_by": None,
                    "signature_stub": False,
                    "source_signature_confirmed": False,
                    "closed_at": None,
                },
                deep=True,
            )
        )
