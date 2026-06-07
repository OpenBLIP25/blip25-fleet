"""MQTT client (paho-mqtt v2): TLS, LWT/birth, publish helpers, cmd dispatch.

Topics, QoS and retain flags come straight from SPEC §2 — they are encoded once
in :data:`Topics` and :func:`publish_*` so callers cannot get them wrong.

Testability: the transport is injectable. Pass a :class:`NullTransport` (or any
object implementing the small paho-like surface used here) to run without a
broker; tests assert on the captured publishes instead of standing up Mosquitto.
"""

from __future__ import annotations

import logging
import ssl
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from .models import (
    Alert,
    CommandResult,
    Event,
    StatusMessage,
    StatusState,
    Telemetry,
    utc_now,
)

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Topics:
    """The SPEC §2 topic strings for one site, with QoS/retain baked in."""

    site: str

    @property
    def telemetry(self) -> str:
        return f"quantar/{self.site}/telemetry"

    @property
    def status(self) -> str:
        return f"quantar/{self.site}/status"

    @property
    def event(self) -> str:
        return f"quantar/{self.site}/event"

    @property
    def alert(self) -> str:
        return f"quantar/{self.site}/alert"

    @property
    def cmd(self) -> str:
        return f"quantar/{self.site}/cmd"

    @property
    def cmd_result(self) -> str:
        return f"quantar/{self.site}/cmd/result"


# QoS/retain per SPEC §2.
QOS_TELEMETRY, RETAIN_TELEMETRY = 0, False
QOS_STATUS, RETAIN_STATUS = 1, True
QOS_EVENT, RETAIN_EVENT = 1, False
QOS_ALERT, RETAIN_ALERT = 1, True
QOS_CMD, RETAIN_CMD = 1, False
QOS_CMD_RESULT, RETAIN_CMD_RESULT = 1, False


@dataclass
class CapturedPublish:
    """A publish recorded by :class:`NullTransport` for assertions."""

    topic: str
    payload: str
    qos: int
    retain: bool


class NullTransport:
    """In-memory stand-in for ``paho.mqtt.client.Client`` used in tests/--mock.

    Implements only the surface :class:`MqttClient` touches. It records publishes
    and can inject inbound messages via :meth:`feed`.
    """

    def __init__(self) -> None:
        self.published: list[CapturedPublish] = []
        self.will: CapturedPublish | None = None
        self.connected = False
        self.subscriptions: list[tuple[str, int]] = []
        self._on_message: Callable | None = None
        self._on_connect: Callable | None = None
        self._lwt: CapturedPublish | None = None

    # paho-like surface ----------------------------------------------------- #
    def tls_set_context(self, context) -> None:  # noqa: ANN001
        pass

    def will_set(self, topic, payload, qos=0, retain=False) -> None:  # noqa: ANN001
        self.will = CapturedPublish(topic, payload, qos, retain)

    def connect(self, host, port, keepalive) -> None:  # noqa: ANN001
        self.connected = True
        if self._on_connect:
            self._on_connect(self, None, None, 0, None)

    def reconnect(self) -> None:
        self.connected = True

    def loop_start(self) -> None:
        pass

    def loop_stop(self) -> None:
        pass

    def disconnect(self) -> None:
        # Emulate the broker publishing the retained LWT on ungraceful drop only;
        # a clean disconnect does not fire the will.
        self.connected = False

    def subscribe(self, topic, qos=0) -> None:  # noqa: ANN001
        self.subscriptions.append((topic, qos))

    def publish(self, topic, payload, qos=0, retain=False):  # noqa: ANN001
        self.published.append(CapturedPublish(topic, payload, qos, retain))
        return _Info()

    # test helpers ----------------------------------------------------------- #
    def feed(self, topic: str, payload: str) -> None:
        """Inject an inbound message to exercise the cmd dispatch path."""
        if self._on_message:
            self._on_message(self, None, _Msg(topic, payload.encode("utf-8")))


class _Info:
    rc = 0

    def wait_for_publish(self, timeout=None):  # noqa: ANN001
        return True


class _Msg:
    def __init__(self, topic: str, payload: bytes) -> None:
        self.topic = topic
        self.payload = payload


@dataclass
class MqttConfigView:
    """The subset of config :class:`MqttClient` needs (decoupled from settings)."""

    host: str
    port: int
    tls: bool
    ca_cert: str | None
    client_cert: str | None
    client_key: str | None
    client_id: str
    keepalive_s: int = 30
    reconnect_min_s: float = 1.0
    reconnect_max_s: float = 60.0


# Callback receiving a raw inbound cmd payload (JSON str) -> handled out of band.
CmdCallback = Callable[[str], None]


class MqttClient:
    """Wraps a paho v2 client (or NullTransport) with SPEC-correct publishing."""

    def __init__(
        self,
        cfg: MqttConfigView,
        *,
        site: str,
        agent_version: str,
        verbs_version: int,
        on_cmd: CmdCallback | None = None,
        transport=None,  # noqa: ANN001 — inject NullTransport in tests
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._cfg = cfg
        self._site = site
        self._topics = Topics(site)
        self._agent_version = agent_version
        self._verbs_version = verbs_version
        self._on_cmd = on_cmd
        self._clock = clock
        self._sleep = sleep
        self._fw_ver: str | None = None
        self._station_name: str | None = None
        self._stop = threading.Event()
        # Tracks live connection state so the reconnect loop does NOT churn a
        # healthy connection (paho's network loop already auto-reconnects; the
        # manual loop is only a backstop for when that has given up).
        self._connected = False
        self._client = transport if transport is not None else self._build_paho()

    @property
    def topics(self) -> Topics:
        return self._topics

    def set_identity(self, *, fw_ver: str | None, station_name: str | None) -> None:
        """Set identity fields used in the birth message (called after RSS reads)."""
        self._fw_ver = fw_ver
        self._station_name = station_name

    # -- paho construction --------------------------------------------------- #
    def _build_paho(self):
        import paho.mqtt.client as mqtt

        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=self._cfg.client_id,
            protocol=mqtt.MQTTv311,
        )
        if self._cfg.tls:
            ctx = ssl.create_default_context(cafile=self._cfg.ca_cert)
            if self._cfg.client_cert and self._cfg.client_key:
                ctx.load_cert_chain(self._cfg.client_cert, self._cfg.client_key)
            client.tls_set_context(ctx)
        client.on_connect = self._on_connect
        client.on_message = self._on_message
        client.on_disconnect = self._on_disconnect
        return client

    # -- lifecycle ----------------------------------------------------------- #
    def connect(self) -> None:
        """Register LWT, connect, start the network loop, publish birth+subscribe.

        For NullTransport the on_connect callback fires synchronously inside
        ``connect``; for paho it fires from the network thread.
        """
        lwt = StatusMessage(
            site=self._site, state=StatusState.offline, ts=utc_now()
        )
        self._client.will_set(
            self._topics.status,
            lwt.model_dump_json(),
            qos=QOS_STATUS,
            retain=RETAIN_STATUS,
        )
        # NullTransport calls on_connect inside connect(); wire it so feed() works.
        if isinstance(self._client, NullTransport):
            self._client._on_connect = self._on_connect
            self._client._on_message = self._on_message
        self._client.connect(self._cfg.host, self._cfg.port, self._cfg.keepalive_s)
        self._client.loop_start()

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):  # noqa: ANN001, ARG002
        rc = int(getattr(reason_code, "value", reason_code) or 0)
        if rc != 0:
            log.error("MQTT connect failed rc=%s", rc)
            return
        self._connected = True
        log.info("MQTT connected; publishing birth + subscribing to cmd")
        self.publish_birth()
        self._client.subscribe(self._topics.cmd, QOS_CMD)

    def _on_disconnect(self, *args, **kwargs):  # noqa: ANN002, ANN003, ARG002
        self._connected = False
        log.warning("MQTT disconnected; relying on reconnect/backoff")

    def _on_message(self, client, userdata, msg):  # noqa: ANN001, ARG002
        if msg.topic != self._topics.cmd:
            return
        payload = msg.payload.decode("utf-8", "replace")
        log.debug("inbound cmd on %s: %s", msg.topic, payload[:200])
        if self._on_cmd is not None:
            try:
                self._on_cmd(payload)
            except Exception:  # noqa: BLE001 — never let a bad cmd kill the loop
                log.exception("on_cmd callback raised")

    def reconnect_loop(self) -> None:
        """Backstop reconnect-with-backoff loop (run in a thread by main).

        paho's network loop already auto-reconnects a dropped connection; this
        loop only acts when the client is **actually disconnected**, so it never
        churns a healthy connection. (The previous version called ``reconnect()``
        unconditionally every ``reconnect_min_s`` — which tore down and rebuilt a
        good connection ~once a second.)
        """
        delay = self._cfg.reconnect_min_s
        while not self._stop.is_set():
            self._stop.wait(delay)
            if self._stop.is_set():
                break
            if self._connected:
                delay = self._cfg.reconnect_min_s
                continue
            try:
                self._client.reconnect()  # on success, _on_connect sets _connected
                delay = self._cfg.reconnect_min_s
            except Exception as exc:  # noqa: BLE001
                log.warning("reconnect failed: %s (backoff %.1fs)", exc, delay)
                delay = min(delay * 2, self._cfg.reconnect_max_s)

    def disconnect(self) -> None:
        self._stop.set()
        try:
            self._client.loop_stop()
            self._client.disconnect()
        except Exception:  # noqa: BLE001
            pass

    # -- publish helpers (SPEC §2 QoS/retain) -------------------------------- #
    def publish_birth(self) -> None:
        msg = StatusMessage(
            site=self._site,
            state=StatusState.online,
            ts=utc_now(),
            agent_version=self._agent_version,
            verbs_version=self._verbs_version,
            fw_ver=self._fw_ver,
            station_name=self._station_name,
        )
        self._client.publish(
            self._topics.status,
            msg.model_dump_json(),
            qos=QOS_STATUS,
            retain=RETAIN_STATUS,
        )

    def publish_offline(self) -> None:
        """Explicit retained offline (graceful shutdown — the LWT only fires on drop)."""
        msg = StatusMessage(site=self._site, state=StatusState.offline, ts=utc_now())
        self._client.publish(
            self._topics.status,
            msg.model_dump_json(),
            qos=QOS_STATUS,
            retain=RETAIN_STATUS,
        )

    def publish_telemetry(self, t: Telemetry) -> None:
        self._client.publish(
            self._topics.telemetry,
            t.model_dump_json(),
            qos=QOS_TELEMETRY,
            retain=RETAIN_TELEMETRY,
        )

    def publish_event(self, e: Event) -> None:
        self._client.publish(
            self._topics.event,
            e.model_dump_json(),
            qos=QOS_EVENT,
            retain=RETAIN_EVENT,
        )

    def publish_alert(self, a: Alert) -> None:
        self._client.publish(
            self._topics.alert,
            a.model_dump_json(),
            qos=QOS_ALERT,
            retain=RETAIN_ALERT,
        )

    def publish_cmd_result(self, r: CommandResult) -> None:
        self._client.publish(
            self._topics.cmd_result,
            r.model_dump_json(),
            qos=QOS_CMD_RESULT,
            retain=RETAIN_CMD_RESULT,
        )

    @property
    def transport(self):  # noqa: ANN201 — used by tests/api
        return self._client
