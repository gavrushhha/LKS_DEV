"""Явно включаемые серверные пользователи и права для разработки."""

from hashlib import sha256
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.core.deps import User
from app.core.errors import ApiError


class StubPrincipal(BaseModel):
    """Доверенный тестовый пользователь из серверного файла."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    id: UUID
    login: str
    roles: tuple[
        Literal[
            "student",
            "teacher",
            "reviewer",
            "parent",
            "curator",
            "deanery",
            "methodist",
            "admin",
            "operator",
            "developer",
            "tester",
            "program_head",
            "department_staff",
        ],
        ...,
    ]
    group_ids: tuple[str, ...] = ()
    child_ids: tuple[UUID, ...] = ()
    child_group_ids: tuple[str, ...] = ()
    managed_group_ids: tuple[str, ...] = ()
    gradebook_group_ids: tuple[str, ...] = ()
    gradebook_offering_ids: tuple[UUID, ...] = ()
    managed_offering_ids: tuple[UUID, ...] = ()


class StubGrant(BaseModel):
    """Разрешение конкретному пользователю на ресурс и действия."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    user_id: UUID
    resource: Literal[
        "offering",
        "group",
        "grading_scale",
        "gradebook",
        "reports",
        "request_template",
        "student_request",
        "student",
        "thesis_work",
        "teacher",
        "teacher_doc",
    ]
    resource_id: str
    actions: tuple[
        Literal[
            "sick_leave_create",
            "workload_read",
            "workload_export",
            "workload_pay_read",
            "workload_pay_export",
            "course_list",
            "rpd_history",
            "rpd_download",
            "rpd_upload",
            "fos_history",
            "fos_download",
            "fos_upload",
            "doc_create",
            "doc_read",
            "doc_task_read",
            "doc_write",
            "doc_download",
            "doc_submit",
            "doc_sed_register",
            "doc_archive",
            "doc_approve",
            "doc_reject",
            "sick_leave_read",
            "sick_leave_download",
            "sick_leave_submit",
            "thesis_create",
            "thesis_review",
            "thesis_admit",
            "thesis_revoke_admission",
            "read",
            "write",
            "assign",
            "unlink",
            "delete",
            "submit",
            "approve",
            "return",
            "apply",
            "recall",
            "statement_submit",
            "statement_sign",
            "statement_close",
            "retake_transition",
            "statement_return",
            "statement_annul",
            "statement_reopen",
        ],
        ...,
    ]


class StubPolicy(BaseModel):
    """Политика разработки с хэшами токенов и ресурсными разрешениями."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    principals: tuple[StubPrincipal, ...]
    token_hashes: dict[str, UUID]
    grants: tuple[StubGrant, ...] = ()


class StubAccessProvider:
    """Локальный заменяемый источник решений без неявных разрешений."""

    def __init__(self, policy: StubPolicy) -> None:
        """Принять проверенную серверную политику."""
        self.policy = policy
        identities = [principal.id for principal in policy.principals]
        if len(set(identities)) != len(identities) or not set(policy.token_hashes.values()) <= set(
            identities
        ):
            raise ValueError("Неоднозначные или неизвестные пользователи политики")
        if any(
            len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest)
            for digest in policy.token_hashes
        ):
            raise ValueError("Ожидается SHA-256 токена в нижнем регистре")
        # Исключить кэш положительных решений по прежним широким разрешениям.
        self.namespace = "v2:" + sha256(policy.model_dump_json().encode()).hexdigest()
        self._admins = {str(p.id) for p in policy.principals if "admin" in p.roles}

    @classmethod
    def from_file(cls, path: str, *, environment: str) -> "StubAccessProvider":
        """Загрузить политику только в среде разработки."""
        if environment != "dev":
            raise ValueError("Заглушка прав разрешена только в dev")
        return cls(StubPolicy.model_validate_json(Path(path).read_text(encoding="utf-8")))

    def authenticate(self, token: str) -> User:
        """Подтвердить тестовый токен по серверному SHA-256 без разбора клиентских ролей."""
        user_id = self.policy.token_hashes.get(sha256(token.encode()).hexdigest())
        principal = next((p for p in self.policy.principals if p.id == user_id), None)
        if principal is None:
            raise ApiError(401, "unauthorized", "Недействительный токен")
        return self._principal_user(principal)

    @staticmethod
    def _principal_user(principal: StubPrincipal) -> User:
        """Преобразовать доверенную запись политики в пользователя."""
        return User(
            id=str(principal.id),
            login=principal.login,
            roles=principal.roles,
            schedule_group_ids=principal.group_ids,
            schedule_child_ids=tuple(map(str, principal.child_ids)),
            journal_child_group_ids=principal.child_group_ids,
            managed_group_ids=principal.managed_group_ids,
            gradebook_group_ids=principal.gradebook_group_ids,
            gradebook_offering_ids=principal.gradebook_offering_ids,
            managed_offering_ids=principal.managed_offering_ids,
        )

    async def resolve(self, owner_id: UUID) -> User:
        """Получить актуальную личность владельца из dev-политики."""
        principal = next((p for p in self.policy.principals if p.id == owner_id), None)
        if principal is None:
            raise ApiError(403, "insufficient_scope", "Владелец задания больше не найден")
        return self._principal_user(principal)

    async def has_access(self, user_id: str, resource: str, resource_id: str, action: str) -> bool:
        """Получить явное разрешение на ресурс и действие."""
        allow_wildcard = resource not in {"student", "thesis_work", "teacher", "teacher_doc"} or (
            resource == "thesis_work" and action == "read" and user_id in self._admins
        )
        if action == "course_list" or action.startswith(("rpd_", "fos_", "workload_")):
            allow_wildcard = False
        return any(
            str(grant.user_id) == user_id
            and grant.resource == resource
            and (allow_wildcard if grant.resource_id == "*" else grant.resource_id == resource_id)
            and action in grant.actions
            for grant in self.policy.grants
        )
