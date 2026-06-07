"""Rules engine — the backend is the PRIMARY alert publisher (SPEC §3.3).

It evaluates incoming telemetry/status against configurable thresholds and
maintains, per ``(site, kind)``, a retained alert "latch":

* on **trip**  -> publish retained ``quantar/<site>/alert {active:true}``  + notify Slack
* on **clear** -> publish retained ``quantar/<site>/alert {active:false}`` + notify Slack

Alert kinds (SPEC §3.3): ``offline | over_temp | under_voltage | alarm_active |
station_disabled``. ``offline`` is backend-only (an offline Pi can't announce
itself) and is driven by the retained ``status`` going to ``offline`` (and by a
freshness sweep). Hysteresis (separate trip/clear bounds) avoids flapping.

The engine is pure-ish: an AlertSink (publish + db + slack) is injected and the
clock is injectable. No I/O at import time.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol

from .config import Thresholds
from .models import Alert, AlertKind, AlertSeverity, Status, Telemetry


def _now() -> datetime:
    return datetime.now(tz=UTC)


class AlertSink(Protocol):
    """Side-effect surface for the rules engine (injected; mock in tests)."""

    async def publish_alert(self, alert: Alert) -> None:
        """Publish the retained ``quantar/<site>/alert`` message."""

    async def store_alert(self, alert: Alert) -> None:
        """Persist the alert edge to the DB (history of record)."""

    async def notify_slack(self, alert: Alert) -> None:
        """Notify Slack of a trip/clear edge."""


SeverityFor = Callable[[AlertKind], AlertSeverity]


@dataclass(slots=True)
class _LatchState:
    active: bool = False


@dataclass(slots=True)
class RulesEngine:
    """Threshold rules over telemetry/status with retained-alert latches."""

    thresholds: Thresholds
    sink: AlertSink
    clock: Callable[[], datetime] = _now
    # per (site, kind) -> latch state
    _latches: dict[tuple[str, str], _LatchState] = field(default_factory=dict)

    # All evaluated kinds default to critical severity (the HA-bridged set).
    _severity: dict[AlertKind, AlertSeverity] = field(
        default_factory=lambda: {
            "offline": "critical",
            "over_temp": "critical",
            "under_voltage": "critical",
            "alarm_active": "warning",
            "station_disabled": "critical",
        }
    )

    def _latch(self, site: str, kind: str) -> _LatchState:
        return self._latches.setdefault((site, kind), _LatchState())

    async def _edge(
        self,
        site: str,
        kind: AlertKind,
        active: bool,
        message: str,
        value: float | None = None,
        threshold: float | None = None,
    ) -> bool:
        """Apply a latch transition; publish+store+notify only on an edge.

        Returns True if an edge was emitted (state changed), else False.
        """
        latch = self._latch(site, kind)
        if latch.active == active:
            return False  # no edge -> idempotent, no republish/notify spam
        latch.active = active
        alert = Alert(
            site=site,
            ts=self.clock(),
            severity=self._severity.get(kind, "critical"),
            kind=kind,
            active=active,
            value=value,
            threshold=threshold,
            message=message,
        )
        # Publish retained alert first (the canonical latch), then persist+notify.
        await self.sink.publish_alert(alert)
        await self.sink.store_alert(alert)
        await self.sink.notify_slack(alert)
        return True

    # -- telemetry-driven rules -----------------------------------------

    async def evaluate_telemetry(self, t: Telemetry) -> list[AlertKind]:
        """Evaluate one telemetry sample. Returns the kinds whose latch changed."""
        edges: list[AlertKind] = []

        # over_temp (heatsink) with hysteresis
        hk = t.temp.heatsink_c
        if hk is not None:
            latch = self._latch(t.site, "over_temp")
            if not latch.active and hk >= self.thresholds.heatsink_trip_c:
                if await self._edge(
                    t.site, "over_temp", True,
                    f"Heatsink {hk:.1f}°C exceeds {self.thresholds.heatsink_trip_c:.0f}°C",
                    value=hk, threshold=self.thresholds.heatsink_trip_c,
                ):
                    edges.append("over_temp")
            elif latch.active and hk <= self.thresholds.heatsink_clear_c:
                if await self._edge(
                    t.site, "over_temp", False,
                    f"Heatsink recovered to {hk:.1f}°C",
                    value=hk, threshold=self.thresholds.heatsink_clear_c,
                ):
                    edges.append("over_temp")

        # under_voltage across monitored rails / battery
        if await self._evaluate_under_voltage(t):
            edges.append("under_voltage")

        # alarm_active (any internal alarm present)
        active_alarms = t.alarms.active or []
        uv_kind: AlertKind = "alarm_active"
        if active_alarms:
            if await self._edge(
                t.site, uv_kind, True,
                f"Station alarms active: {', '.join(active_alarms)}",
                value=float(len(active_alarms)),
            ):
                edges.append(uv_kind)
        else:
            if await self._edge(t.site, uv_kind, False, "Station alarms cleared", value=0.0):
                edges.append(uv_kind)

        # station_disabled (enabled flag is False)
        if t.station.enabled is not None:
            if t.station.enabled is False:
                if await self._edge(
                    t.site, "station_disabled", True, "Station is DISABLED (off-air)"
                ):
                    edges.append("station_disabled")
            else:
                if await self._edge(
                    t.site, "station_disabled", False, "Station re-enabled"
                ):
                    edges.append("station_disabled")

        return edges

    async def _evaluate_under_voltage(self, t: Telemetry) -> bool:
        """Under-voltage latch over all monitored rails; hysteresis on clear."""
        rails: list[tuple[str, float | None, float]] = [
            ("28V", t.power.v28, self.thresholds.v28_min),
            ("14V", t.power.v14, self.thresholds.v14_min),
            ("5V", t.power.v5, self.thresholds.v5_min),
            ("BATT", t.power.batt_v, self.thresholds.batt_min_v),
        ]
        # A rail is "low" below its min; "clear" only once back above min+margin.
        margin = self.thresholds.voltage_clear_margin_v
        latch = self._latch(t.site, "under_voltage")

        offending: list[tuple[str, float, float]] = [
            (name, v, mn) for name, v, mn in rails if v is not None and v < mn
        ]
        if not latch.active and offending:
            name, v, mn = offending[0]
            return await self._edge(
                t.site, "under_voltage", True,
                f"{name} rail {v:.2f}V below {mn:.2f}V",
                value=v, threshold=mn,
            )
        if latch.active:
            # clear only if EVERY monitored rail is back above min + margin
            still_low = [
                (name, v, mn)
                for name, v, mn in rails
                if v is not None and v < (mn + margin)
            ]
            if not still_low:
                return await self._edge(
                    t.site, "under_voltage", False, "All rails recovered"
                )
        return False

    # -- status-driven rules (offline) ----------------------------------

    async def evaluate_status(self, s: Status) -> bool:
        """Drive the ``offline`` alert latch from the retained status topic."""
        if s.state == "offline":
            return await self._edge(
                s.site, "offline", True, f"Site {s.site} is OFFLINE (LWT)"
            )
        return await self._edge(
            s.site, "offline", False, f"Site {s.site} is back ONLINE"
        )

    async def mark_offline(self, site: str, reason: str) -> bool:
        """Synthesise an offline trip from the freshness sweep (backend-only)."""
        return await self._edge(site, "offline", True, reason)

    # -- introspection (tests / API) ------------------------------------

    def is_active(self, site: str, kind: str) -> bool:
        latch = self._latches.get((site, kind))
        return bool(latch and latch.active)
