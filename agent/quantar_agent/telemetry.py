"""Telemetry poller — periodically build + publish a SPEC §3.1 Telemetry message.

Uses only the read-only verbs (STATION_STATUS, RSSI, ALARM RD, GET PA ON) so it
is safe to run on a timer. Serial access is serialised behind the same lock the
command queue uses; while the station is RESETTING the poller skips a tick.

Edge detection:
  * ``in_use`` start/stop -> ``event{in_use_start|in_use_stop}``
  * alarm set/clear        -> ``event{alarm_set|alarm_clear}``

Voltage/temperature come from RAP metering, which needs bench-verified parsing on
real hardware. :func:`parse_rap_metering` is the clearly-named stub: it returns
``(Power(), Temp())`` (all-``null``) unless the backend supplies parsed values, so
telemetry never crashes and emits ``null`` when the rails are unavailable.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable

from .command_queue import CommandQueue, QueueState
from .models import (
    Alarms,
    Event,
    EventKind,
    Power,
    Rf,
    StationState,
    Telemetry,
    Temp,
    utc_now,
)
from .protocol import QuantarProtocol

log = logging.getLogger(__name__)


def parse_rap_metering(raw: str | None) -> tuple[Power, Temp]:
    """Parse RAP metering text into Power/Temp rails.

    NEEDS BENCH VERIFICATION (radio-coupled): the exact RAP metering output
    format (rail labels, scaling) must be confirmed against a real Quantar before
    these fields are trusted. Until then this returns all-``null`` rails so the
    Telemetry message is well-formed but does not assert false values.

    The function is intentionally total: any input (including ``None``) yields a
    valid ``(Power, Temp)`` and never raises.
    """
    # Placeholder: real implementation will regex the RAP "MET" report. We return
    # empty (all-None) rails to satisfy SPEC's "null when unavailable" rule.
    return Power(), Temp()


class TelemetryPoller:
    """Builds + publishes Telemetry on a timer; emits in_use/alarm edge events."""

    def __init__(
        self,
        protocol: QuantarProtocol,
        queue: CommandQueue,
        *,
        site: str,
        publish_telemetry: Callable[[Telemetry], None],
        publish_event: Callable[[Event], None],
        interval_s: float = 15.0,
        started_at: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._p = protocol
        self._q = queue
        self._site = site
        self._publish_telemetry = publish_telemetry
        self._publish_event = publish_event
        self._interval_s = interval_s
        self._clock = clock
        self._started_at = started_at if started_at is not None else clock()
        self._seq = 0
        self._last_in_use: bool | None = None
        self._last_alarms: set[str] = set()
        self._stop = asyncio.Event()

    # -- single-shot sample (used by API /status refresh + tests) ------------ #
    async def sample_once(self) -> Telemetry | None:
        """Acquire the serial lock, read the read-only verbs, build Telemetry.

        Returns ``None`` (skips) if the station is RESETTING.
        """
        if self._q.state == QueueState.RESETTING:
            return None
        async with self._q.lock:
            if self._q.state == QueueState.RESETTING:
                return None
            return await asyncio.to_thread(self._build_locked)

    def _build_locked(self) -> Telemetry:
        """Blocking serial reads — only call while holding the serial lock."""
        status = self._p.station_status()
        rssi = self._p.rssi()
        pa = self._p.pa_on()
        active, alarms_raw = self._p.alarms()
        # in_use derived from STATION_STATUS bit 0x2 (decoded by protocol.in_use()).
        in_use = self._p.in_use()
        power, temp = parse_rap_metering(None)

        self._seq += 1
        uptime = int(self._clock() - self._started_at)
        tel = Telemetry(
            site=self._site,
            ts=utc_now(),
            seq=self._seq,
            uptime_s=uptime,
            station=StationState(
                enabled=status.enabled,
                repeater=status.repeater,
                pa_on=pa if pa is not None else status.pa_on,
                status_raw=status.raw or None,
            ),
            rf=Rf(rssi_dbm=rssi),
            power=power,
            temp=temp,
            alarms=Alarms(active=active, count=len(active), raw=alarms_raw or None),
            in_use=bool(in_use),
        )
        return tel

    def _emit_edges(self, tel: Telemetry) -> None:
        """Compare against last sample and publish edge events."""
        # in_use edge
        cur_in_use = tel.in_use
        if self._last_in_use is not None and cur_in_use != self._last_in_use:
            kind = EventKind.in_use_start if cur_in_use else EventKind.in_use_stop
            self._publish_event(
                Event(site=self._site, kind=kind, detail={"seq": tel.seq})
            )
        self._last_in_use = cur_in_use

        # alarm set/clear edges
        cur = set(tel.alarms.active)
        newly_set = cur - self._last_alarms
        cleared = self._last_alarms - cur
        for name in sorted(newly_set):
            self._publish_event(
                Event(site=self._site, kind=EventKind.alarm_set, detail={"alarm": name})
            )
        for name in sorted(cleared):
            self._publish_event(
                Event(
                    site=self._site,
                    kind=EventKind.alarm_clear,
                    detail={"alarm": name},
                )
            )
        self._last_alarms = cur

    async def tick(self) -> Telemetry | None:
        """One poll cycle: sample, emit edges, publish telemetry."""
        tel = await self.sample_once()
        if tel is None:
            return None
        self._emit_edges(tel)
        self._publish_telemetry(tel)
        return tel

    async def run(self) -> None:
        """Loop forever (until :meth:`stop`) sampling every ``interval_s``."""
        log.info("telemetry poller started (interval=%.1fs)", self._interval_s)
        while not self._stop.is_set():
            try:
                await self.tick()
            except Exception:  # noqa: BLE001 — a bad sample must not kill the loop
                log.exception("telemetry tick failed")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._interval_s)
            except TimeoutError:
                pass

    def stop(self) -> None:
        self._stop.set()
