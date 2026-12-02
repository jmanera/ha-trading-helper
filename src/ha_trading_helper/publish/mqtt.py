"""Long-lived MQTT connection with a last-will so HA marks entities unavailable if we die."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from types import TracebackType
from typing import Any, Self

import aiomqtt
import structlog

from ha_trading_helper.config import Settings
from ha_trading_helper.publish.payloads import ENTITY_SUFFIXES, Message

log = structlog.get_logger(__name__)


class MqttPublisher:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._client: aiomqtt.Client | None = None

    @property
    def status_topic(self) -> str:
        return f"{self.settings.base_topic}/status"

    def _new_client(self) -> aiomqtt.Client:
        return aiomqtt.Client(
            hostname=self.settings.mqtt_host,
            port=self.settings.mqtt_port,
            username=self.settings.mqtt_username,
            password=self.settings.mqtt_password,
            identifier=f"{self.settings.base_topic}-publisher",
            will=aiomqtt.Will(self.status_topic, "offline", qos=1, retain=True),
        )

    async def connect(self) -> aiomqtt.Client:
        client = self._new_client()
        await client.__aenter__()
        self._client = client
        await client.publish(self.status_topic, "online", qos=1, retain=True)
        return client

    async def close(self) -> None:
        if self._client is None:
            return
        try:
            await self._client.publish(self.status_topic, "offline", qos=1, retain=True)
        finally:
            await self._client.__aexit__(None, None, None)
            self._client = None

    async def __aenter__(self) -> Self:
        await self.connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def retained_pairs(self, wait: float = 2.0) -> set[str]:
        """Slugs of the pairs whose discovery configs are retained on the broker.

        Covers pairs published by earlier runs (e.g. before a quote currency change),
        which this process would otherwise never remove.
        """
        s = self.settings
        topic = f"{s.discovery_prefix}/+/{s.base_topic}/+/config"
        client = self._client or await self.connect()
        found: set[str] = set()
        await client.subscribe(topic)
        try:
            async with asyncio.timeout(wait):
                async for msg in client.messages:
                    object_id = str(msg.topic).split("/")[-2]
                    for suffix in ENTITY_SUFFIXES:
                        if msg.payload and object_id.endswith(suffix):
                            found.add(object_id.removesuffix(suffix))
        except TimeoutError:
            pass
        finally:
            await client.unsubscribe(topic)
        return found

    async def send(self, messages: list[Message]) -> None:
        """Publish all messages; reconnect once if the broker dropped us."""
        for attempt in (1, 2):
            try:
                client = self._client or await self.connect()
                await client.publish(self.status_topic, "online", qos=1, retain=True)
                for msg in messages:
                    await client.publish(msg.topic, msg.payload, qos=1, retain=msg.retain)
                return
            except aiomqtt.MqttError as exc:
                log.warning("mqtt_publish_failed", attempt=attempt, error=str(exc))
                if self._client is not None:
                    try:
                        await self._client.__aexit__(None, None, None)
                    except aiomqtt.MqttError:
                        pass
                self._client = None
                if attempt == 2:
                    raise


async def serve_requests(
    settings: Settings,
    handle: Callable[[dict[str, Any]], Awaitable[list[dict[str, Any]]]],
    *,
    retry_seconds: float = 5.0,
) -> None:
    """Answer messages on ``<base>/telegram/in`` with replies on ``<base>/telegram/out``.

    Uses its own connection so it never competes with the publisher for messages.
    Runs until cancelled, reconnecting if the broker goes away.
    """
    topic_in = f"{settings.base_topic}/telegram/in"
    topic_out = f"{settings.base_topic}/telegram/out"
    while True:
        try:
            async with aiomqtt.Client(
                hostname=settings.mqtt_host,
                port=settings.mqtt_port,
                username=settings.mqtt_username,
                password=settings.mqtt_password,
                identifier=f"{settings.base_topic}-telegram",
            ) as client:
                await client.subscribe(topic_in, qos=1)
                log.info("telegram_bridge_ready", topic=topic_in)
                async for msg in client.messages:
                    try:
                        raw = msg.payload.decode() if isinstance(msg.payload, bytes) else ""
                        event = json.loads(raw)
                        replies = await handle(event if isinstance(event, dict) else {})
                    except Exception:
                        log.exception("telegram_request_failed")
                        continue
                    for reply in replies:
                        await client.publish(topic_out, json.dumps(reply), qos=1)
        except aiomqtt.MqttError as exc:
            log.warning("telegram_bridge_disconnected", error=str(exc))
            await asyncio.sleep(retry_seconds)


async def listen(
    settings: Settings,
    topic: str,
    handle: Callable[[str], Awaitable[None]],
    *,
    name: str = "commands",
    retry_seconds: float = 5.0,
) -> None:
    """Call ``handle`` with the text of every message on ``topic`` until cancelled.

    Own connection, like ``serve_requests``; reconnects if the broker goes away.
    """
    while True:
        try:
            async with aiomqtt.Client(
                hostname=settings.mqtt_host,
                port=settings.mqtt_port,
                username=settings.mqtt_username,
                password=settings.mqtt_password,
                identifier=f"{settings.base_topic}-{name}",
            ) as client:
                await client.subscribe(topic, qos=1)
                log.info("mqtt_listening", topic=topic)
                async for msg in client.messages:
                    if msg.retain:
                        continue  # a stale command left on the broker, not a new request
                    raw = msg.payload.decode() if isinstance(msg.payload, bytes) else ""
                    try:
                        await handle(raw)
                    except Exception:
                        log.exception("mqtt_command_failed", topic=topic)
        except aiomqtt.MqttError as exc:
            log.warning("mqtt_listener_disconnected", topic=topic, error=str(exc))
            await asyncio.sleep(retry_seconds)
