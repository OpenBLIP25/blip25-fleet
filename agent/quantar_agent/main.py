"""Entry point — wire the agent together and run until shutdown.

``quantar-agent [--mock] [--config PATH]``:
  * builds the serial backend (real PySerial or in-memory MockSerialBackend),
  * loads the verb allowlist,
  * constructs protocol -> executor -> command queue,
  * connects MQTT (real broker, or NullTransport in --mock),
  * starts the telemetry poller + the localhost debug API,
  * dispatches inbound ``cmd`` payloads through the queue,
  * shuts down gracefully on SIGINT/SIGTERM (publishes retained offline).

NOTHING here runs at import time — only inside :func:`main`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
import threading
import time

from . import __version__
from .api import AppState, create_app
from .catalog import Catalog, load_catalog
from .command_queue import CommandQueue
from .config import AgentConfig, load_config
from .executor import CommandExecutor
from .models import Alert, AlertKind, Command, Severity, Telemetry, utc_now
from .mqtt_client import MqttClient, MqttConfigView, NullTransport
from .protocol import QuantarProtocol
from .serial_backend import MockSerialBackend, PySerialBackend, SerialBackend
from .telemetry import TelemetryPoller


def _configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stdout,
        format='{"ts":"%(asctime)s","level":"%(levelname)s","logger":"%(name)s","msg":%(message)r}',
    )


log = logging.getLogger("quantar_agent.main")


class Agent:
    """Owns all long-lived objects and the run/stop lifecycle."""

    def __init__(self, cfg: AgentConfig, catalog: Catalog) -> None:
        self.cfg = cfg
        self.catalog = catalog
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop = asyncio.Event()
        self._offline_alert_suppressed_until = 0.0
        # Cap concurrent inbound-cmd handlers so a burst on quantar/<site>/cmd
        # cannot spawn unbounded coroutines. The queue still serialises actual
        # serial execution; this only bounds parsing/handling fan-out.
        self._cmd_handlers = asyncio.Semaphore(8)

        self.backend: SerialBackend = self._make_backend()
        self.protocol = QuantarProtocol(
            self.backend,
            cmd_timeout=cfg.serial_cmd_timeout_s,
            reconnect_factory=self._make_backend if not cfg.mock else None,
        )

        # MQTT (real or null transport)
        transport = NullTransport() if cfg.mock else None
        self.mqtt = MqttClient(
            MqttConfigView(
                host=cfg.mqtt.host,
                port=cfg.mqtt.port,
                tls=cfg.mqtt.tls,
                ca_cert=cfg.mqtt.ca_cert,
                client_cert=cfg.mqtt.client_cert,
                client_key=cfg.mqtt.client_key,
                client_id=cfg.mqtt_client_id,
                keepalive_s=cfg.mqtt.keepalive_s,
                reconnect_min_s=cfg.mqtt.reconnect_min_s,
                reconnect_max_s=cfg.mqtt.reconnect_max_s,
            ),
            site=cfg.site,
            agent_version=__version__,
            verbs_version=catalog.version,
            on_cmd=self._on_cmd_payload,
            transport=transport,
        )

        # Executor + queue
        self.executor = CommandExecutor(
            self.protocol,
            catalog,
            site=cfg.site,
            publish_event=self.mqtt.publish_event,
            publish_telemetry=self.mqtt.publish_telemetry,
            build_telemetry=self._build_telemetry_blocking,
            reset_grace_s=cfg.reset_grace_s,
            reset_stable_gap_s=cfg.reset_stable_gap_s,
            reset_poll_interval_s=cfg.reset_poll_interval_s,
            suppress_offline_alert=self._suppress_offline_alert,
        )
        self.queue = CommandQueue(
            catalog,
            self.executor,
            site=cfg.site,
            cmd_ttl_s=cfg.cmd_ttl_s,
            clock_skew_s=cfg.clock_skew_s,
            nonce_lru_size=cfg.nonce_lru_size,
        )

        # Telemetry poller
        self.poller = TelemetryPoller(
            self.protocol,
            self.queue,
            site=cfg.site,
            publish_telemetry=self._publish_telemetry,
            publish_event=self.mqtt.publish_event,
            interval_s=cfg.poll_interval_s,
        )

        # Debug API state
        self.api_state = AppState(catalog, self.queue, cfg.site)

    # -- factories ----------------------------------------------------------- #
    def _make_backend(self) -> SerialBackend:
        if self.cfg.mock:
            return MockSerialBackend(deferred_reset_s=self.cfg.mock_deferred_reset_s)
        return PySerialBackend(self.cfg.serial_port, self.cfg.serial_baud)

    # -- offline-alert suppression (used during reset recovery) -------------- #
    def _suppress_offline_alert(self, seconds: float) -> None:
        self._offline_alert_suppressed_until = time.monotonic() + seconds
        log.info("offline alert suppressed for %.1fs (reset recovery)", seconds)

    def _offline_alert_suppressed(self) -> bool:
        return time.monotonic() < self._offline_alert_suppressed_until

    # -- telemetry helpers --------------------------------------------------- #
    def _publish_telemetry(self, tel: Telemetry) -> None:
        self.api_state.last_telemetry = tel
        self.mqtt.publish_telemetry(tel)

    def _build_telemetry_blocking(self) -> Telemetry | None:
        """Build telemetry synchronously (called under the serial lock already)."""
        try:
            return self.poller._build_locked()  # lock already held by executor
        except Exception:  # noqa: BLE001
            log.exception("telemetry build failed")
            return None

    # -- inbound cmd dispatch ------------------------------------------------ #
    def _on_cmd_payload(self, payload: str) -> None:
        """Called from the MQTT thread; marshal onto the event loop."""
        if self._loop is None:
            return
        asyncio.run_coroutine_threadsafe(self._handle_cmd(payload), self._loop)

    async def _handle_cmd(self, payload: str) -> None:
        async with self._cmd_handlers:
            try:
                data = json.loads(payload)
                cmd = Command.model_validate(data)
            except Exception as exc:  # noqa: BLE001 — malformed payload is not actionable
                log.warning("dropping malformed cmd payload: %s", exc)
                return
            result = await self.queue.submit(cmd)
            self.mqtt.publish_cmd_result(result)

    # -- lifecycle ----------------------------------------------------------- #
    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        log.info("agent starting: site=%s mock=%s", self.cfg.site, self.cfg.mock)

        # Identity for the birth message (best-effort RSS reads).
        try:
            await asyncio.to_thread(self._init_station)
        except Exception:  # noqa: BLE001
            log.exception("station init failed (continuing)")

        self.mqtt.connect()

        tasks: list[asyncio.Task] = [asyncio.create_task(self.poller.run())]

        if self.cfg.api.enabled:
            tasks.append(asyncio.create_task(self._run_api()))

        # Reconnect loop runs in a thread (paho only; NullTransport is a no-op).
        if not self.cfg.mock:
            threading.Thread(
                target=self.mqtt.reconnect_loop, name="mqtt-reconnect", daemon=True
            ).start()

        await self._stop.wait()
        log.info("shutdown requested")
        self.poller.stop()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._shutdown()

    def _init_station(self) -> None:
        self.protocol.enter_rss()
        ident = self.protocol.identity()
        self.mqtt.set_identity(
            fw_ver=ident.get("fw_ver"), station_name=ident.get("station_name")
        )

    async def _run_api(self) -> None:
        import uvicorn

        app = create_app(self.api_state)
        config = uvicorn.Config(
            app,
            host=self.cfg.api.host,
            port=self.cfg.api.port,
            log_level="warning",
        )
        server = uvicorn.Server(config)
        await server.serve()

    def _shutdown(self) -> None:
        log.info("publishing offline + closing serial")
        try:
            self.mqtt.publish_offline()
        except Exception:  # noqa: BLE001
            pass
        self.mqtt.disconnect()
        self.backend.close()

    def request_stop(self) -> None:
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._stop.set)

    # exposed for completeness / future local hazard alerts
    def maybe_publish_offline_alert(self, value: float, threshold: float) -> None:
        if self._offline_alert_suppressed():
            return
        self.mqtt.publish_alert(
            Alert(
                site=self.cfg.site,
                ts=utc_now(),
                severity=Severity.critical,
                kind=AlertKind.offline,
                active=True,
                value=value,
                threshold=threshold,
                message="locally-detected hazard",
            )
        )


def _build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="quantar-agent", description="Quantar fleet Pi agent")
    p.add_argument("--config", default=None, help="path to config.yaml")
    p.add_argument("--mock", action="store_true", help="use the in-memory fake Quantar")
    p.add_argument("--no-api", action="store_true", help="disable the localhost debug API")
    return p


def main(argv: list[str] | None = None) -> int:
    _configure_logging()
    args = _build_arg_parser().parse_args(argv)

    overrides: dict = {}
    if args.mock:
        overrides["mock"] = True
    cfg = load_config(args.config, **overrides)
    if args.no_api:
        cfg.api.enabled = False

    catalog = load_catalog(cfg.verbs_path)

    agent = Agent(cfg, catalog)

    def _signal_handler(signum, frame):  # noqa: ANN001, ARG001
        log.info("signal %s received", signum)
        agent.request_stop()

    signal.signal(signal.SIGINT, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)

    try:
        asyncio.run(agent.run())
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
