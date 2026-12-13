"""Подтверждаемая публикация CloudEvents ведомостей через AMQP."""

import json
from uuid import UUID

import aio_pika
from aio_pika.abc import AbstractExchange
from pamqp.commands import Basic

from app.core.errors import ApiError


class AmqpStatementPublisher:
    """AMQP адаптер persistent сообщений с обязательным подтверждением брокера."""

    def __init__(self, exchange: AbstractExchange) -> None:
        """Принять объявленный оператором exchange из общей AMQP сессии worker."""
        self._exchange = exchange

    async def publish(self, envelope: dict[str, object]) -> None:
        """Опубликовать согласованный тип и дождаться Ack без изменения event id."""
        event_type = envelope.get("type")
        if event_type not in {"statement.formed", "statement.closed"} or envelope.get("specversion") != "1.0":
            raise ApiError(503, "statement_event_invalid", "Конверт события ведомости некорректен")
        try:
            event_id = str(UUID(str(envelope["id"])))
        except (KeyError, ValueError) as exc:
            raise ApiError(503, "statement_event_invalid", "Идентификатор события некорректен") from exc
        confirmation = await self._exchange.publish(
            aio_pika.Message(
                body=json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode(),
                content_type="application/cloudevents+json",
                message_id=event_id,
                type=str(event_type),
                delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            ),
            routing_key=str(event_type),
            mandatory=True,
            timeout=5,
        )
        if not isinstance(confirmation, Basic.Ack):
            raise ApiError(503, "statement_publish_unconfirmed", "Брокер не подтвердил событие ведомости")
