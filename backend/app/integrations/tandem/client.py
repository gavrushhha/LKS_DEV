"""Клиент REST JSON адаптера ТАНДЕМ.Интеграция по разделу 5.6.2 руководства."""

import asyncio
from dataclasses import dataclass
from typing import Literal
from uuid import UUID, uuid4

import httpx

from app.integrations.tandem import BusError as BusError
from app.integrations.tandem.catalog import decode_fields, encode_fields

type Operation = Literal["insert", "update", "delete"]


@dataclass(frozen=True)
class BusMutation:
    """Изменение одной записи справочника Тандема."""

    operation: Operation
    entity: str
    record_id: UUID
    fields: dict[str, object]


class TandemBusClient:
    """Клиент исходящего REST-адаптера мастер-системы."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        base_url: str,
        username: str,
        password: str,
        source: str,
        destination: str,
        timeout_seconds: float = 10,
    ) -> None:
        url = httpx.URL(base_url)
        if (
            url.scheme not in ("http", "https")
            or not url.host
            or url.userinfo
            or url.query
            or url.fragment
            or not all((username, password, source, destination))
        ):
            raise ValueError("Укажите URL шины, учётные данные и коды обеих подсистем")
        self.http = http
        self.base_url = str(url).rstrip("/")
        self.auth = httpx.BasicAuth(username, password)
        self.source = source
        self.destination = destination
        self.timeout_seconds = timeout_seconds

    async def _exchange(
        self, operation: str, message_id: UUID, entity: str, record: dict[str, object]
    ) -> dict[str, object]:
        header = {
            "messageId": str(message_id),
            "srcSubsystemCode": self.source,
            "dstSubsystemCode": self.destination,
            "representation": "COMPLETE",
        }
        try:
            async with asyncio.timeout(self.timeout_seconds):
                result = await self.http.post(
                    f"{self.base_url}/{operation}",
                    auth=self.auth,
                    headers={"Content-Type": "application/json;charset=UTF-8", "Accept": "application/json"},
                    json={"request": {"header": header, "body": {"entityList": [{entity: record}]}}},
                    follow_redirects=False,
                )
        except (httpx.RequestError, TimeoutError) as exc:
            raise BusError(f"Ошибка соединения с шиной ({type(exc).__name__})") from None
        if not result.is_success:
            raise BusError(f"Tandem HTTP {result.status_code}")
        try:
            response = result.json()["response"]
            if not isinstance(response, dict):
                raise ValueError
            if "error" in response:
                raise BusError("Шина отклонила запрос (response.error)")
            UUID(response["header"]["messageId"])
        except (TypeError, ValueError, KeyError, AttributeError):
            raise BusError("Некорректный формат ответа шины") from None
        return response

    @staticmethod
    def _record(response: dict[str, object], entity: str, record_id: UUID) -> dict[str, object] | None:
        try:
            body = response["body"]
            if not isinstance(body, dict) or not isinstance(items := body["entityList"], list):
                raise ValueError
            if not items:
                return None
            if len(items) != 1:
                raise ValueError
            record = items[0][entity]
            if not isinstance(record, dict) or UUID(record["id"]) != record_id:
                raise ValueError
            return decode_fields(entity, {k: v for k, v in record.items() if k != "id"})
        except (ValueError, TypeError, KeyError, AttributeError):
            raise BusError("Ответ шины не подтверждает запрошенную запись") from None

    async def retrieve(self, entity: str, record_id: UUID) -> dict[str, object] | None:
        """Прочитать запись по внешнему GUID и вернуть её поля."""
        response = await self._exchange("retrieve", uuid4(), entity, {"id": str(record_id)})
        # НСИ может подтвердить пустую выборку одним заголовком с messageId.
        if response.keys() == {"header"}:
            return None
        return self._record(response, entity, record_id)

    async def send(
        self, message_id: UUID, operation: Operation, entity: str, record_id: UUID, fields: dict[str, object]
    ) -> None:
        """Передать изменение и проверить подтверждение шины."""
        if (
            operation not in {"insert", "update", "delete"}
            or "id" in fields
            or (operation == "delete" and fields)
        ):
            raise BusError("Некорректная операция или поля записи Тандема")
        record = {"id": str(record_id), **encode_fields(entity, fields)}
        response = await self._exchange(operation, message_id, entity, record)
        if operation == "delete":
            return
        if self._record(response, entity, record_id) is None:
            raise BusError("Шина не подтвердила отправленную запись")
