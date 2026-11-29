"""Общие вспомогательные функции для скриптов синхронизации расписания."""

from sqlalchemy.engine import make_url

_TANDEM_DATABASES = frozenset({"unisirius", "nsisirius"})


def validate_lks_write_dsn(dsn: str) -> str:
    """Проверить, что строка подключения указывает на отдельную БД ЛКС."""
    if not dsn or not dsn.strip():
        raise ValueError("Для записи должна быть настроена отдельная БД ЛКС")
    database = (make_url(dsn).database or "").lower()
    if database in _TANDEM_DATABASES:
        raise ValueError("Для записи должна быть настроена отдельная БД ЛКС")
    return dsn
