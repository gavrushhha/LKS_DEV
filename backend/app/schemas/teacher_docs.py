"""Запросы документов преподавателя и параметры загрузки вложений."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

DocStatus = Literal["draft", "in_review", "approved", "rejected", "archived"]


class DocCreate(BaseModel):
    """Тип и заголовок нового документа без клиентского владельца и статуса."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    type: str = Field(min_length=1, max_length=64, pattern=r"^[^\u0000]+$")
    title: str = Field(min_length=1, max_length=500, pattern=r"^[^\u0000]+$")


class DocPatch(BaseModel):
    """Разрешённые изменения полей черновика."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    type: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[^\u0000]+$")
    title: str | None = Field(default=None, min_length=1, max_length=500, pattern=r"^[^\u0000]+$")

    @model_validator(mode="after")
    def validate_changes(self) -> "DocPatch":
        """Отклонить пустую правку и явное обнуление обязательного поля."""
        if not self.model_fields_set or any(getattr(self, name) is None for name in self.model_fields_set):
            raise ValueError("Укажите непустое изменение типа или заголовка")
        return self


class AttachmentCreate(BaseModel):
    """Ожидаемые имя, MIME и точный размер нового файла."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    filename: str = Field(min_length=1, max_length=255, pattern=r"^[^\x00-\x1f\x7f/\\]+$")
    media_type: str = Field(
        min_length=3, max_length=127, pattern=r"^[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*$"
    )
    size_bytes: int = Field(gt=0, le=2_147_483_647, strict=True)


class AttachmentResult(BaseModel):
    """Метаданные вложения без внутренних ключей хранилища."""

    model_config = ConfigDict(from_attributes=True)
    id: UUID
    filename: str
    media_type: str
    size_bytes: int
    ready: bool


class UploadForm(BaseModel):
    """Подписанная форма S3, ограниченная одним вложением."""

    url: str
    fields: dict[str, str]
    expires_in: int = 900


class AttachmentUpload(BaseModel):
    """Созданное вложение и форма его загрузки."""

    attachment: AttachmentResult
    upload: UploadForm


class DocResult(BaseModel):
    """Карточка документа с метаданными вложений."""

    model_config = ConfigDict(from_attributes=True)
    id: UUID
    owner_teacher_id: UUID
    type: str
    title: str
    status: DocStatus
    attachments: list[AttachmentResult] = Field(default_factory=list)


class DocArchiveResult(BaseModel):
    """Подтверждение архивирования без полей карточки и метаданных файлов."""

    id: UUID
    status: Literal["archived"]


class DocList(BaseModel):
    """Страница собственных документов в стабильном порядке UUID."""

    items: list[DocResult]
    next_cursor: UUID | None = None
