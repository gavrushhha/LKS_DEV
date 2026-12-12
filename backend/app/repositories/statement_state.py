"""Общая защитная граница записи по локальному состоянию ведомости."""

from app.core.errors import ApiError
from app.domain.rules import statement_is_locked


def require_writable_statement(status: str | None, *, closed_status: int = 403) -> None:
    """Разрешить None/draft, блокировать фиксацию и отдельно отклонить неизвестное состояние."""
    if not statement_is_locked(status):
        return
    if status not in {"formed", "signed", "closed"}:
        raise ApiError(503, "statement_state_unavailable", "Состояние ведомости не сопоставлено")
    raise ApiError(closed_status, "statement_closed", "Ведомость зафиксирована, подписана или закрыта")
