"""QuantarProtocol — the prompt state machine + decoders + reset recovery.

Wraps a :class:`~quantar_agent.serial_backend.SerialBackend`. The decode logic is
lifted directly from the proven ``tools/quantar.py`` (STATION_STATUS char[17]
enable, char[18] bit 0x1 repeater) and extended for RSSI / alarms / PA.

The headline safety routine is :meth:`reset_recovery`, the SPEC §5 deferred-reset
sequence: send, suppress, sleep ``deferred_s``, poll for a *stable* prompt
(answer twice ~3 s apart), re-enter RSS, verify STATION_STATUS.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass

from .serial_backend import PROMPTS, SerialBackend

log = logging.getLogger(__name__)


@dataclass
class StationStatus:
    """Decoded ``GET STATION_STATUS 4`` result."""

    enabled: bool | None
    repeater: bool | None
    pa_on: bool | None
    raw: str


def _payload_line(resp: str) -> str:
    """Extract the status payload line from a raw response (strip echo/prompt)."""
    for ln in resp.replace("\r", "").split("\n"):
        s = ln.strip()
        if not s:
            continue
        if s.endswith(PROMPTS):
            continue
        if "STATION_STATUS" in s.upper():  # the echoed command line
            continue
        return s
    return ""


class QuantarProtocol:
    """Service-terminal protocol: navigation, single commands, decoders."""

    def __init__(
        self,
        backend: SerialBackend,
        *,
        cmd_timeout: float = 3.0,
        reconnect_factory=None,
        sleep=time.sleep,
        clock=time.monotonic,
    ) -> None:
        self._b = backend
        self.cmd_timeout = cmd_timeout
        # Optional callable returning a fresh SerialBackend, used to reconnect
        # after a transport failure.
        self._reconnect_factory = reconnect_factory
        self._sleep = sleep
        self._clock = clock

    # -- low-level ----------------------------------------------------------- #
    def cmd(self, text: str, overall: float | None = None) -> str:
        """Send a CR-terminated command and read until a prompt.

        Reconnects once on transport error if a reconnect factory was supplied.
        """
        timeout = self.cmd_timeout if overall is None else overall
        try:
            self._b.reset_input()
            self._b.write(text.encode("latin1", "replace") + b"\r")
            return self._b.read_until_prompt(timeout)
        except Exception as exc:  # noqa: BLE001 — transport failure -> reconnect
            log.warning("serial cmd %r failed: %s", text, exc)
            if self._reconnect_factory is None:
                raise
            self._reconnect()
            self._b.reset_input()
            self._b.write(text.encode("latin1", "replace") + b"\r")
            return self._b.read_until_prompt(timeout)

    def _reconnect(self) -> None:
        if self._reconnect_factory is None:
            return
        log.info("reconnecting serial backend")
        try:
            self._b.close()
        except Exception:  # noqa: BLE001
            pass
        self._b = self._reconnect_factory()

    @property
    def backend(self) -> SerialBackend:
        return self._b

    # -- navigation ---------------------------------------------------------- #
    def goto_root(self) -> str:
        """CR; if not at ]-O, EXIT up to 3x (mirrors setDeviceToMainPrompt)."""
        r = self.cmd("")
        for _ in range(3):
            if "]-O" in r:
                break
            r = self.cmd("EXIT")
        return r

    def enter_rss(self) -> str:
        """goto_root -> ``PCTL -ECHO OFF`` -> ``DORSS`` (RSS: prompt)."""
        self.goto_root()
        self.cmd("PCTL -ECHO OFF")
        return self.cmd("DORSS")

    # -- decoders ------------------------------------------------------------ #
    def station_status(self) -> StationStatus:
        """``GET STATION_STATUS 4`` -> decoded (enabled, repeater, pa_on, raw).

        Decode rules from tools/quantar.py:
          * char[17] in 89AB -> enabled; in CDEF -> disabled.
          * char[18] bit 0x1 -> repeater on.
        ``pa_on`` is encoded by the mock in char[18] bit 0x4; on real hardware
        PA state comes from :meth:`pa_on` (``GET PA ON``) instead.
        """
        resp = self.cmd("GET STATION_STATUS 4")
        line = _payload_line(resp).upper()
        enabled: bool | None = None
        repeater: bool | None = None
        pa_on: bool | None = None
        try:
            nib17 = line[17]
            if nib17 in "89AB":
                enabled = True
            elif nib17 in "CDEF":
                enabled = False
        except IndexError:
            pass
        try:
            n18 = int(line[18], 16)
            repeater = bool(n18 & 0x1)
            pa_on = bool(n18 & 0x4)
        except (IndexError, ValueError):
            pass
        return StationStatus(enabled=enabled, repeater=repeater, pa_on=pa_on, raw=line)

    def in_use(self) -> bool | None:
        """Derive rx-busy / repeating-now from STATION_STATUS char[18] bit 0x2."""
        line = _payload_line(self.cmd("GET STATION_STATUS 4")).upper()
        try:
            return bool(int(line[18], 16) & 0x2)
        except (IndexError, ValueError):
            return None

    _RSSI_RE = re.compile(r"(-?\d+(?:\.\d+)?)\s*dbm", re.IGNORECASE)

    def rssi(self, samples: int = 1, dwell: int = 1) -> float | None:
        """``GET DSP RSSI`` -> dBm float (or None if unparseable)."""
        resp = self.cmd(f"GET DSP RSSI {samples} {dwell} SHORT")
        m = self._RSSI_RE.search(resp)
        return float(m.group(1)) if m else None

    def pa_on(self) -> bool | None:
        """``GET PA ON`` -> True/False (or None)."""
        resp = self.cmd("GET PA ON").upper()
        if "PA = ON" in resp or re.search(r"\bPA\b.*\bON\b", resp):
            return True
        if "PA = OFF" in resp or re.search(r"\bPA\b.*\bOFF\b", resp):
            return False
        return None

    _ORD_PWR_RE = re.compile(r"PA_ORD_PWR\s*=\s*\[?\s*(-?\d+(?:\.\d+)?)", re.IGNORECASE)

    def pa_ordered_power(self) -> float | None:
        """``GET PA ORD_PWR`` -> the station's ordered/rated forward power (W).

        Parses the ``PA_ORD_PWR = [<watts>]`` reply. Returns ``None`` if the
        station does not answer or the value cannot be parsed (caller decides how
        to treat an unknown rating).
        """
        resp = self.cmd("GET PA ORD_PWR")
        m = self._ORD_PWR_RE.search(resp)
        return float(m.group(1)) if m else None

    def alarms(self) -> tuple[list[str], str]:
        """``ALARM RD`` -> (active alarm names, raw text)."""
        resp = self.cmd("ALARM RD")
        active: list[str] = []
        for ln in resp.replace("\r", "").split("\n"):
            s = ln.strip()
            up = s.upper()
            if not s or s.endswith(PROMPTS):
                continue
            if "NO ACTIVE ALARM" in up or up.startswith("ALARM RD"):
                continue
            if "ALARM" in up and "ACTIVE" in up:
                # "ALARM: RX_SYNTH_LOCK ACTIVE" -> RX_SYNTH_LOCK
                name = re.sub(r"^ALARM:?\s*", "", s, flags=re.IGNORECASE)
                name = re.sub(r"\s*ACTIVE\s*$", "", name, flags=re.IGNORECASE)
                if name:
                    active.append(name.strip().upper())
        return active, resp

    def identity(self) -> dict[str, str | None]:
        """Best-effort identity snapshot for the birth message."""

        def _val(resp: str) -> str | None:
            line = _payload_line(resp)
            if "=" in line:
                return line.split("=", 1)[1].strip()
            return line or None

        return {
            "station_name": _val(self.cmd("GET STN NAME")),
            "fw_ver": _val(self.cmd("GET FW_VER SC")),
        }

    # -- deferred reset recovery (SPEC §5) ----------------------------------- #
    def reset_recovery(
        self,
        command: str,
        *,
        deferred_s: float,
        expected_enabled: bool | None = None,
        stable_gap_s: float = 3.0,
        poll_timeout_s: float | None = None,
        poll_interval_s: float = 1.0,
    ) -> StationStatus:
        """Run the SPEC §5 deferred-reset recovery for ``command``.

        Steps (the caller is responsible for the ``event{reset_begin}`` /
        ``reset_complete`` MQTT publishes and for marking state ``RESETTING``):

          2. Send the verb's command; capture the ``RSS:`` reply.
          4. Sleep ``deferred_s`` (the window before the station reboots).
          5. Poll for a *stable* prompt: it must answer twice ~``stable_gap_s``
             apart (the station answers briefly, reboots, then comes back).
          6. Re-enter RSS (goto_root -> PCTL -ECHO OFF -> DORSS).
          7. ``GET STATION_STATUS 4``, verify expected state.

        Returns the verified :class:`StationStatus`. Raises
        :class:`ResetRecoveryError` if the station does not come back stable or
        fails verification.
        """
        if poll_timeout_s is None:
            # Generous ceiling: the deferred window plus headroom for the reboot.
            poll_timeout_s = deferred_s * 3 + 30.0

        # 2. Send the command; the radio returns its prompt immediately.
        reply = self.cmd(command)
        log.info("reset command %r sent, immediate reply=%r", command, reply[:80])

        # 4. Sleep the deferred window — the station is still up here, then drops.
        self._sleep(deferred_s)

        # 5. Poll for a STABLE prompt: two successful answers >= stable_gap_s apart.
        if not self._await_stable_prompt(
            stable_gap_s=stable_gap_s,
            poll_timeout_s=poll_timeout_s,
            poll_interval_s=poll_interval_s,
        ):
            raise ResetRecoveryError(
                f"station did not return a stable prompt within {poll_timeout_s}s"
            )

        # 6. Re-enter RSS (echo off + DORSS).
        self.enter_rss()

        # 7. Verify STATION_STATUS.
        status = self.station_status()
        if expected_enabled is not None and status.enabled is not None:
            if status.enabled != expected_enabled:
                raise ResetRecoveryError(
                    f"post-reset enabled={status.enabled}, expected {expected_enabled}"
                )
        log.info(
            "reset recovery verified: enabled=%s repeater=%s",
            status.enabled,
            status.repeater,
        )
        return status

    def _prompt_answers(self) -> bool:
        """One poll: send a bare CR, return True iff a known prompt comes back."""
        try:
            r = self.cmd("", overall=min(self.cmd_timeout, 2.0))
        except Exception as exc:  # noqa: BLE001 — transport down during reboot
            log.debug("poll error (expected during reboot): %s", exc)
            return False
        return r.rstrip().endswith(PROMPTS)

    def _await_stable_prompt(
        self,
        *,
        stable_gap_s: float,
        poll_timeout_s: float,
        poll_interval_s: float,
    ) -> bool:
        """Poll until the prompt answers twice >= ``stable_gap_s`` apart.

        This guards against catching the controller in the brief pre-reboot
        window: a single answer is not enough; it must still be answering after
        the gap, proving it actually came back up rather than being about to drop.
        """
        deadline = self._clock() + poll_timeout_s
        first_ok_at: float | None = None
        while self._clock() < deadline:
            if self._prompt_answers():
                now = self._clock()
                if first_ok_at is None:
                    first_ok_at = now
                    log.debug("first stable-prompt hit at %.3f", now)
                elif now - first_ok_at >= stable_gap_s:
                    return True
            else:
                # Lost it again (reboot in progress): require a fresh streak.
                first_ok_at = None
            self._sleep(poll_interval_s)
        # Final check in case the loop exited exactly on a good streak.
        if first_ok_at is not None and self._prompt_answers():
            if self._clock() - first_ok_at >= stable_gap_s:
                return True
        return False


class ResetRecoveryError(RuntimeError):
    """Station failed to recover from a deferred reset within bounds."""
