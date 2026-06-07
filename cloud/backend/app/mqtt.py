"""MQTT transport — paho v2 TLS client (backend cert).

Subscribes (SPEC §2 wildcards): ``quantar/+/telemetry``, ``.../status``,
``.../event``, ``.../alert``, ``.../cmd/result``. Dispatches inbound messages to
the DB ingest + rules engine, resolves command-result waiters, and publishes
``quantar/<site>/cmd`` (QoS1) on behalf of the commander.

Design notes:
* paho runs its network loop on its own thread; inbound messages are marshalled
  onto the asyncio loop via ``run_coroutine_threadsafe`` so all DB/rules work
  stays on the loop.
* It implements :class:`~app.commander.CommandTransport` so the commander can
  publish + await results.
* Reconnect/backoff is delegated to paho's built-in ``reconnect_delay_set``.
* Nothing connects at import time; call :meth:`start`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
from typing import Any

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion

from .commander import ResultWaiterRegistry
from .config import Settings
from .db import Database
from .models import (
    Alert,
    Cmd,
    CmdResult,
    Event,
    Status,
    Telemetry,
)
from .rules import RulesEngine

log = logging.getLogger("quantar.mqtt")

_TELEMETRY = "quantar/+/telemetry"
_STATUS = "quantar/+/status"
_EVENT = "quantar/+/event"
_ALERT = "quantar/+/alert"
_CMD_RESULT = "quantar/+/cmd/result"


def _site_from_topic(topic: str) -> str | None:
    parts = topic.split("/")
    return parts[1] if len(parts) >= 2 and parts[0] == "quantar" else None


class MqttBridge:
    """paho client wired to DB ingest, rules, and the command path."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        rules: RulesEngine,
        waiters: ResultWaiterRegistry,
    ) -> None:
        self._s = settings
        self._db = db
        self._rules = rules
        self._waiters = waiters
        self._loop: asyncio.AbstractEventLoop | None = None
        self._client = mqtt.Client(
            callback_api_version=CallbackAPIVersion.VERSION2,
            client_id=settings.mqtt_client_id,
            protocol=mqtt.MQTTv311,
            clean_session=True,
        )
        self._connected = asyncio.Event()

    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    # -- lifecycle -------------------------------------------------------

    def _configure_tls(self) -> None:
        if not self._s.mqtt_tls_enable:
            return
        ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
        if self._s.mqtt_ca_cert:
            ctx.load_verify_locations(cafile=self._s.mqtt_ca_cert)
        if self._s.mqtt_client_cert and self._s.mqtt_client_key:
            ctx.load_cert_chain(self._s.mqtt_client_cert, self._s.mqtt_client_key)
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        self._client.tls_set_context(ctx)

    async def start(self) -> None:
        """Connect + start the network loop. Returns once the connect is dispatched."""
        self._loop = asyncio.get_running_loop()
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.on_message = self._on_message
        self._client.reconnect_delay_set(
            min_delay=int(self._s.mqtt_reconnect_min_s),
            max_delay=int(self._s.mqtt_reconnect_max_s),
        )
        self._configure_tls()
        # connect_async + loop_start: non-blocking, paho owns reconnection.
        self._client.connect_async(
            self._s.mqtt_host, self._s.mqtt_port, keepalive=self._s.mqtt_keepalive
        )
        self._client.loop_start()

    async def stop(self) -> None:
        self._client.loop_stop()
        try:
            self._client.disconnect()
        except Exception:  # noqa: BLE001
            pass

    # -- paho callbacks (run on paho's thread) --------------------------

    def _on_connect(self, client: mqtt.Client, userdata: Any, flags: Any, rc: Any, props: Any = None) -> None:
        log.info("mqtt connected rc=%s", rc)
        for topic in (_TELEMETRY, _STATUS, _EVENT, _ALERT, _CMD_RESULT):
            client.subscribe(topic, qos=1)
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._connected.set)

    def _on_disconnect(self, client: mqtt.Client, userdata: Any, *args: Any) -> None:
        log.warning("mqtt disconnected args=%s", args)
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._connected.clear)

    def _on_message(self, client: mqtt.Client, userdata: Any, msg: mqtt.MQTTMessage) -> None:
        if self._loop is None:
            return
        # marshal onto the asyncio loop
        asyncio.run_coroutine_threadsafe(
            self._dispatch(msg.topic, msg.payload), self._loop
        )

    # -- dispatch (on the asyncio loop) ---------------------------------

    async def _dispatch(self, topic: str, payload: bytes) -> None:
        try:
            data = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            log.warning("dropping non-JSON message on %s", topic)
            return
        try:
            if topic.endswith("/cmd/result"):
                await self._handle_result(data)
            elif topic.endswith("/telemetry"):
                await self._handle_telemetry(data)
            elif topic.endswith("/status"):
                await self._handle_status(data)
            elif topic.endswith("/event"):
                await self._handle_event(data)
            elif topic.endswith("/alert"):
                await self._handle_alert(data)
        except Exception:  # noqa: BLE001 - one bad message must not kill the loop
            log.exception("error handling message on %s", topic)

    async def _handle_telemetry(self, data: dict[str, Any]) -> None:
        t = Telemetry.model_validate(data)
        await self._db.insert_telemetry(t)
        await self._rules.evaluate_telemetry(t)

    async def _handle_status(self, data: dict[str, Any]) -> None:
        s = Status.model_validate(data)
        await self._db.upsert_status(s)
        await self._rules.evaluate_status(s)

    async def _handle_event(self, data: dict[str, Any]) -> None:
        e = Event.model_validate(data)
        await self._db.insert_event(e)

    async def _handle_alert(self, data: dict[str, Any]) -> None:
        # Agent-published alerts (defense-in-depth hazard) are persisted but the
        # backend rules engine owns the canonical retained set (SPEC §3.3).
        a = Alert.model_validate(data)
        await self._db.insert_alert(a)

    async def _handle_result(self, data: dict[str, Any]) -> None:
        r = CmdResult.model_validate(data)
        if not self._waiters.resolve(r):
            log.info("cmd/result for %s had no waiter (late/duplicate)", r.id)

    # -- CommandTransport implementation --------------------------------

    def register_waiter(self, cmd_id: str) -> None:
        self._waiters.register_waiter(cmd_id)

    def cancel_waiter(self, cmd_id: str) -> None:
        self._waiters.cancel_waiter(cmd_id)

    async def await_result(self, cmd_id: str, timeout_s: float) -> CmdResult:
        return await self._waiters.await_result(cmd_id, timeout_s)

    async def publish_cmd_to(self, site: str, cmd: Cmd) -> None:
        """Publish a ``cmd`` to ``quantar/<site>/cmd`` (QoS1, no-retain; SPEC §2)."""
        topic = f"quantar/{site}/cmd"
        payload = cmd.model_dump_json().encode("utf-8")
        info = self._client.publish(topic, payload, qos=1, retain=False)
        await asyncio.to_thread(info.wait_for_publish, 5.0)

    async def publish_alert(self, alert: Alert) -> None:
        """Publish a retained ``quantar/<site>/alert`` (QoS1, RETAIN; SPEC §2)."""
        topic = f"quantar/{alert.site}/alert"
        payload = alert.model_dump_json().encode("utf-8")
        info = self._client.publish(topic, payload, qos=1, retain=True)
        await asyncio.to_thread(info.wait_for_publish, 5.0)


class PublishAdapter:
    """Adapts :class:`MqttBridge` to publish a Cmd to the right site topic.

    The wire :class:`~app.models.Cmd` has no ``site`` field (SPEC §3.4 carries
    the site in the topic). This adapter remembers the site for the next publish
    so the commander can stay site-agnostic about the transport. It implements
    :class:`~app.commander.CommandTransport`.
    """

    def __init__(self, bridge: MqttBridge, site: str) -> None:
        self._bridge = bridge
        self._site = site

    def register_waiter(self, cmd_id: str) -> None:
        self._bridge.register_waiter(cmd_id)

    def cancel_waiter(self, cmd_id: str) -> None:
        self._bridge.cancel_waiter(cmd_id)

    async def await_result(self, cmd_id: str, timeout_s: float) -> CmdResult:
        return await self._bridge.await_result(cmd_id, timeout_s)

    async def publish_cmd(self, cmd: Cmd) -> None:
        await self._bridge.publish_cmd_to(self._site, cmd)


class AlertSinkMqtt:
    """:class:`~app.rules.AlertSink` backed by MQTT publish + DB + Slack."""

    def __init__(self, bridge: MqttBridge, db: Database, slack_notify: Any) -> None:
        self._bridge = bridge
        self._db = db
        self._slack_notify = slack_notify

    async def publish_alert(self, alert: Alert) -> None:
        await self._bridge.publish_alert(alert)

    async def store_alert(self, alert: Alert) -> None:
        await self._db.insert_alert(alert)

    async def notify_slack(self, alert: Alert) -> None:
        if self._slack_notify is not None:
            await self._slack_notify(alert)
