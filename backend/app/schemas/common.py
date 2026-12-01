"""Общие схемы ответов."""

from pydantic import BaseModel, Field

from app.schemas.dictionaries import DICTIONARY_ID_PATTERN


class PageMeta(BaseModel):
    next_cursor: str | None = None
    total: int | None = None
    limit: int = Field(default=50, ge=1, le=200)


class Ref(BaseModel):
    id: str = Field(pattern=DICTIONARY_ID_PATTERN)
    name: str
