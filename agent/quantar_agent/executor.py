"""Command executor — runs a validated verb against the station.

This is the function the :class:`~quantar_agent.command_queue.CommandQueue` calls
while holding the serial lock. It bridges the verb catalog, the protocol layer
(including the SPEC §5 deferred-reset recovery), and the MQTT event/telemetry
publishes.

Read-only and rf-affecting verbs run a single command + optional readback.
Reset-causing verbs (``station_disable``, ``reset``) run the full recovery
sequence: ``event{reset_begin}`` -> send + suppress + wait + poll-for-stable ->
re-enter RSS -> verify STATION_STATUS -> ``event{reset_complete}`` + fresh
telemetry -> ``cmd/result{ok}``.

All serial work is sync and offloaded with ``asyncio.to_thread`` so the asyncio
event loop is never blocked.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

from .catalog import Catalog
from .command_queue import CommandContext
from .models import CommandStatus, Event, EventKind, Telemetry
from .protocol import QuantarProtocol, ResetRecoveryError

log = logging.getLogger(__name__)


class CommandExecutor:
    """Executes one verb at a time (called under the queue's serial lock)."""

    def __init__(
        self,
        protocol: QuantarProtocol,
        catalog: Catalog,
        *,
        site: str,
        publish_event: Callable[[Event], None],
        publish_telemetry: Callable[[Telemetry], None] | None = None,
        build_telemetry: Callable[[], Telemetry | None] | None = None,
        reset_grace_s: float = 10.0,
        reset_stable_gap_s: float = 3.0,
        reset_poll_interval_s: float = 1.0,
        suppress_offline_alert: Callable[[float], None] | None = None,
    ) -> None:
        self._p = protocol
        self._catalog = catalog
        self._site = site
        self._publish_event = publish_event
        self._publish_telemetry = publish_telemetry
        self._build_telemetry = build_telemetry
        self._reset_grace_s = reset_grace_s
        self._reset_stable_gap_s = reset_stable_gap_s
        self._reset_poll_interval_s = reset_poll_interval_s
        self._suppress_offline_alert = suppress_offline_alert

    async def __call__(
        self,
        verb_name: str,
        resolved_args: dict,
        command_string: str,
        ctx: CommandContext,
    ) -> tuple[CommandStatus, str | None, dict]:
        verb = self._catalog.get(verb_name)
        if verb.is_reset_causing:
            return await self._run_reset(verb_name, resolved_args, command_string)
        return await asyncio.to_thread(
            self._run_simple, verb_name, command_string, resolved_args
        )

    # -- simple verbs (read-only + rf-affecting soft toggles) ---------------- #
    def _run_simple(
        self, verb_name: str, command_string: str, resolved_args: dict | None = None
    ) -> tuple[CommandStatus, str | None, dict]:
        """Blocking; runs under the serial lock via to_thread."""
        resolved_args = resolved_args or {}

        # set_power: verify the requested watts against the station's ordered /
        # rated power BEFORE sending. The catalog static max is a coarse PA
        # rating; this per-station clamp refuses anything above what the PA was
        # actually ordered to deliver. Fail-closed only when we DO know the
        # rating and it is exceeded; if the rating is unknown, allow the
        # static-max-validated value and note it.
        if verb_name == "set_power":
            requested = self._coerce_watts(resolved_args.get("watts"))
            ordered = self._p.pa_ordered_power()
            if requested is not None and ordered is not None and requested > ordered:
                return (
                    CommandStatus.error,
                    f"requested {requested:g}W exceeds station rated {ordered:g}W",
                    {},
                )
            resp = self._p.cmd(command_string)
            pa = self._p.pa_on()
            result = {"pa_on": pa, "ordered_power_w": ordered}
            if ordered is None:
                detail = "TX PWR set (ordered power unknown; static-max validated)"
            else:
                detail = f"TX PWR set ({requested:g}W <= rated {ordered:g}W)"
            return CommandStatus.ok, detail, result

        resp = self._p.cmd(command_string)
        detail = command_string
        result: dict = {}

        if verb_name == "status":
            st = self._p.station_status()
            result = {
                "enabled": st.enabled,
                "repeater": st.repeater,
                "pa_on": st.pa_on,
                "status_raw": st.raw,
            }
            detail = f"enabled={st.enabled} repeater={st.repeater}"
        elif verb_name == "rssi":
            import re

            m = re.search(r"(-?\d+(?:\.\d+)?)\s*dbm", resp, re.IGNORECASE)
            dbm = float(m.group(1)) if m else None
            result = {"rssi_dbm": dbm}
            detail = f"rssi={dbm} dBm"
        elif verb_name == "alarms":
            active, raw = self._p.alarms()
            result = {"active": active, "count": len(active)}
            detail = f"{len(active)} active"
        elif verb_name in ("repeater_on", "repeater_off"):
            # Readback verifies char[18] bit 0x1 (SPEC verbs.yaml readback).
            st = self._p.station_status()
            want = verb_name == "repeater_on"
            if st.repeater is not None and st.repeater != want:
                return (
                    CommandStatus.error,
                    f"readback mismatch: repeater={st.repeater}, wanted {want}",
                    {"repeater": "ON" if st.repeater else "OFF"},
                )
            result = {"repeater": "ON" if st.repeater else "OFF"}
            detail = f"RPTR={'ON' if want else 'OFF'}"

        return CommandStatus.ok, detail, result

    @staticmethod
    def _coerce_watts(value: object) -> float | None:
        """Best-effort parse of the resolved ``watts`` arg to a float."""
        if value is None:
            return None
        try:
            return float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None

    # -- reset-causing verbs: SPEC §5 deferred-reset recovery ---------------- #
    async def _run_reset(
        self, verb_name: str, resolved_args: dict, command_string: str
    ) -> tuple[CommandStatus, str | None, dict]:
        verb = self._catalog.get(verb_name)
        deferred_s = float(verb.deferred_reset_s or 12.0)

        # 1. event{reset_begin}; state is already RESETTING (set by the queue).
        self._publish_event(
            Event(
                site=self._site,
                kind=EventKind.reset_begin,
                detail={"verb": verb_name, "command": command_string, "args": resolved_args},
            )
        )

        # 3. Suppress the offline alert for deferred + grace.
        if self._suppress_offline_alert is not None:
            self._suppress_offline_alert(deferred_s + self._reset_grace_s)

        # Determine the expected post-reset enabled state for verification.
        expected_enabled: bool | None = None
        if verb_name == "station_disable":
            expected_enabled = resolved_args.get("state", "").upper() == "OFF"

        # 2/4/5/6/7. Run the recovery in a worker thread (blocking serial + sleeps).
        try:
            status = await asyncio.to_thread(
                self._p.reset_recovery,
                command_string,
                deferred_s=deferred_s,
                expected_enabled=expected_enabled,
                stable_gap_s=self._reset_stable_gap_s,
                poll_interval_s=self._reset_poll_interval_s,
            )
        except ResetRecoveryError as exc:
            log.error("reset recovery failed: %s", exc)
            return CommandStatus.error, f"reset recovery failed: {exc}", {}

        # 7/8. event{reset_complete} + fresh telemetry, then ok.
        result = {
            "enabled": status.enabled,
            "repeater": status.repeater,
            "pa_on": status.pa_on,
        }
        self._publish_event(
            Event(
                site=self._site,
                kind=EventKind.reset_complete,
                detail={"verb": verb_name, **result},
            )
        )
        if self._build_telemetry is not None and self._publish_telemetry is not None:
            try:
                tel = self._build_telemetry()
                if tel is not None:
                    self._publish_telemetry(tel)
            except Exception:  # noqa: BLE001 — telemetry must not fail the result
                log.exception("post-reset telemetry build failed")

        detail = f"reset-recovery ok: enabled={status.enabled} repeater={status.repeater}"
        return CommandStatus.ok, detail, result
