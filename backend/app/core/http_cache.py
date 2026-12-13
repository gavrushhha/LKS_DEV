"""HTTP-валидаторы для условного чтения."""

import hashlib
import re

_ENTITY_TAG = r'(?:W/)?"[\x21\x23-\x7e\x80-\xff]*"'
_ENTITY_TAG_LIST = re.compile(rf"(?:{_ENTITY_TAG}[ \t]*)?(?:,[ \t]*(?:{_ENTITY_TAG}[ \t]*)?)*")


def weak_etag(payload: str) -> str:
    """Получить слабый валидатор строкового представления."""
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return f'W/"{digest}"'


def etag_matches(if_none_match: str | None, etag: str) -> bool:
    """Сравнить валидаторы GET по правилам слабого сравнения."""
    if if_none_match is None:
        return False
    value = if_none_match.strip(" \t")
    if value == "*":
        return True
    if _ENTITY_TAG_LIST.fullmatch(value) is None:
        return False
    opaque_tag = etag.removeprefix("W/")
    return any(tag.removeprefix("W/") == opaque_tag for tag in re.findall(_ENTITY_TAG, value))
