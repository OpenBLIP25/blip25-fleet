"""Serial transport abstraction for the Quantar service terminal.

The :class:`SerialBackend` ABC isolates the protocol layer (``protocol.py``)
from the physical transport so that:

  * production uses :class:`PySerialBackend` (real ``/dev/ttyUSBx``), and
  * tests / ``--mock`` use :class:`MockSerialBackend`, an in-memory fake Quantar
    that speaks the *real* command strings and simulates the DEFERRED RESET.

Wire settings (from ``tools/quantar.py``): 9600 8N1, no flow control, commands
terminated with a bare CR, decoded as latin-1. Prompts: ``]-O CSS: RSS: RAP:``.

NOTHING here opens a port at import time — :class:`PySerialBackend` opens in
``__init__`` only, and is only constructed by ``main()``.
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod

# Quantar service-terminal prompts, longest-first does not matter (endswith set).
PROMPTS: tuple[str, ...] = ("]-O", "CSS:", "RSS:", "RAP:", "LS:", "DEBUG>")


class SerialBackend(ABC):
    """Minimal byte transport: write a CR-terminated command, read to a prompt."""

    @abstractmethod
    def write(self, data: bytes) -> None:
        """Write raw bytes to the port."""

    @abstractmethod
    def read_until_prompt(self, overall: float = 3.0) -> str:
        """Read until a known prompt is seen or ``overall`` seconds elapse.

        Returns the accumulated text decoded as latin-1.
        """

    @abstractmethod
    def reset_input(self) -> None:
        """Discard any buffered input."""

    @abstractmethod
    def close(self) -> None:
        """Close the transport (idempotent)."""


# --------------------------------------------------------------------------- #
# Real transport                                                              #
# --------------------------------------------------------------------------- #
class PySerialBackend(SerialBackend):
    """pyserial-backed transport — local UART *or* a networked serial port.

    ``port`` is either a device path (``/dev/ttyUSB0``) or a pyserial URL, which
    lets the collector run anywhere and reach the Quantar over the network — the
    "COM-to-Ethernet adapter / collector in another rack" deployment:

      * ``socket://host:port``   — a raw TCP<->serial bridge (e.g. **ser2net** in
        ``raw`` mode, or a hardware serial-device server). The UART parameters
        (9600 8N1) are configured on the *bridge*, not here.
      * ``rfc2217://host:port``  — ser2net/serial server in telnet RFC2217 mode
        (carries the line settings over the wire).
      * ``loop://``              — in-memory loopback (tests).

    NOTE: a raw bridge like ser2net is single-client; while this backend is
    connected, nothing else (a manual ser2net RSS session) can hold the port.
    That is the intended single-owner behaviour — stop the agent to hand the
    port back. Nothing opens at import time; the socket/port opens here only.
    """

    def __init__(self, port: str = "/dev/ttyUSB0", baud: int = 9600) -> None:
        import serial  # local import: never touch hardware libs at module import

        common = dict(
            baudrate=baud,
            bytesize=8,
            parity="N",
            stopbits=1,
            timeout=0.15,
            rtscts=False,
            dsrdtr=False,
            xonxoff=False,
        )
        self._url = "://" in port
        if self._url:
            # Networked transport (socket://, rfc2217://, loop://, ...).
            self._s = serial.serial_for_url(port, **common)
        else:
            self._s = serial.Serial(port, **common)
        # DTR/RTS are physical-UART lines; on a network transport the URL
        # handler treats them as no-ops (and may warn) — guard so neither path
        # raises. They matter only for a real /dev/ttyUSBx.
        for line in ("dtr", "rts"):
            try:
                setattr(self._s, line, True)
            except (OSError, ValueError, AttributeError, NotImplementedError):
                pass
        time.sleep(0.2)
        try:
            self._s.reset_input_buffer()
        except (OSError, AttributeError):
            pass

    def write(self, data: bytes) -> None:
        self._s.write(data)

    def read_until_prompt(self, overall: float = 3.0) -> str:
        buf = b""
        end = time.time() + overall
        while time.time() < end:
            chunk = self._s.read(512)
            if chunk:
                buf += chunk
                if buf.rstrip().decode("latin1", "replace").rstrip().endswith(PROMPTS):
                    break
            elif buf:  # idle after some data: stop
                break
        return buf.decode("latin1", "replace")

    def reset_input(self) -> None:
        self._s.reset_input_buffer()

    def close(self) -> None:
        try:
            self._s.close()
        except Exception:  # noqa: BLE001 — close must never raise on shutdown
            pass


# --------------------------------------------------------------------------- #
# In-memory fake Quantar                                                      #
# --------------------------------------------------------------------------- #
class MockSerialBackend(SerialBackend):
    """In-memory fake Quantar that answers the real command strings.

    State tracked:
      * ``prompt`` — current prompt mode (``]-O``/``CSS:``/``RSS:``/``RAP:``).
      * ``enabled`` — station enable (STATION_STATUS char[17]: ``9`` enabled / ``D`` disabled).
      * ``repeater`` — soft repeat path (STATION_STATUS char[18] bit 0x1).
      * ``pa_on`` — PA on/off.

    Deferred reset: ``SET STATION_DISABLE`` and ``RESET`` return the ``RSS:``
    prompt immediately, then for ``deferred_reset_s`` the station is "rebooting":
    input is swallowed and reads return empty (the agent's recovery sequence must
    poll for a stable prompt). The delay is injectable so tests run fast.
    """

    def __init__(
        self,
        *,
        enabled: bool = True,
        repeater: bool = True,
        pa_on: bool = True,
        deferred_reset_s: float = 0.1,
        rssi_dbm: float = -118.5,
        ord_pwr_w: float = 110.0,
        fw_ver: str = "R20.06.02",
        station_name: str = "MOCK-OVIEDO",
        clock=time.monotonic,
    ) -> None:
        self.prompt = "]-O"
        self.enabled = enabled
        self.repeater = repeater
        self.pa_on = pa_on
        self.ord_pwr_w = ord_pwr_w
        self.deferred_reset_s = deferred_reset_s
        self.rssi_dbm = rssi_dbm
        self.fw_ver = fw_ver
        self.station_name = station_name
        self.echo_on = True
        self.alarms_active: list[str] = []
        self.in_use = False  # set by tests to make STATION_STATUS report rx-busy
        self._clock = clock
        # Time until which the station is rebooting (input swallowed).
        self._reboot_until: float = 0.0
        # True while a reboot is in flight; on first command after the window
        # ends, the controller has dropped back to the root prompt.
        self._reboot_pending: bool = False
        # Pending response for the next read_until_prompt() call.
        self._pending: str = ""
        self.reset_count = 0
        self.disable_toggle_count = 0
        self.set_power_count = 0  # number of SET TX PWR commands actually sent
        self.last_set_power: int | None = None

    # -- transport surface --------------------------------------------------- #
    def write(self, data: bytes) -> None:
        text = data.decode("latin1", "replace").rstrip("\r\n")
        self._pending = self._handle(text)

    def read_until_prompt(self, overall: float = 3.0) -> str:  # noqa: ARG002
        resp = self._pending
        self._pending = ""
        return resp

    def reset_input(self) -> None:
        self._pending = ""

    def close(self) -> None:
        self._pending = ""

    # -- helpers ------------------------------------------------------------- #
    def _rebooting(self) -> bool:
        return self._clock() < self._reboot_until

    def _status_string(self) -> str:
        """Build a STATION_STATUS payload whose char[17]/char[18] encode state.

        Layout (matches the RSS GUI decode in tools/quantar.py):
          * index 17: ``9`` (89AB band) when enabled, ``D`` (CDEF band) when disabled.
          * index 18: low hex nibble, bit 0x1 = repeater on. We also set bit 0x2
            to encode the rx-busy / in-use condition so telemetry can derive it.
        """
        body = "000401416f"  # 16 chars of plausible status payload prefix
        body = body[:17].ljust(17, "0")
        c17 = "9" if self.enabled else "D"
        nib = 0
        if self.repeater:
            nib |= 0x1
        if self.in_use:
            nib |= 0x2
        if self.pa_on:
            nib |= 0x4
        c18 = format(nib, "x")
        return body + c17 + c18 + "8b"

    def _wrap(self, *lines: str) -> str:
        """Wrap response lines and append the current prompt (as the radio does)."""
        out = "\r\n".join(lines)
        if out:
            out += "\r\n"
        return out + self.prompt

    # -- command interpreter ------------------------------------------------- #
    def _handle(self, text: str) -> str:
        # While rebooting, the station swallows everything and returns nothing.
        if self._rebooting():
            return ""

        # First command after the reboot window: controller is back at root.
        if self._reboot_pending:
            self._reboot_pending = False
            self.prompt = "]-O"
            self.echo_on = True

        u = text.strip().upper()

        # bare CR -> just the current prompt
        if u == "":
            return self.prompt

        # navigation
        if u == "EXIT":
            self.prompt = "]-O"
            return self.prompt
        if u.startswith("PCTL -ECHO OFF"):
            self.echo_on = False
            return self._wrap()
        if u.startswith("PCTL -ECHO ON"):
            self.echo_on = True
            return self._wrap()
        if u == "DORSS":
            self.prompt = "RSS:"
            return self.prompt

        # ---- read-only verbs ---- #
        if u.startswith("GET STATION_STATUS"):
            return self._wrap(self._status_string())
        if u.startswith("GET DSP RSSI"):
            return self._wrap(f"RSSI = {self.rssi_dbm:.1f} dBm")
        if u == "ALARM RD" or u.startswith("ALARM RD"):
            if self.alarms_active:
                lines = [f"ALARM: {a} ACTIVE" for a in self.alarms_active]
                return self._wrap(*lines)
            return self._wrap("NO ACTIVE ALARMS")
        if u.startswith("GET PA ORD_PWR"):
            return self._wrap(f"PA_ORD_PWR = [{self.ord_pwr_w:.0f}]")
        if u.startswith("GET PA ON"):
            return self._wrap(f"PA = {'ON' if self.pa_on else 'OFF'}")

        # ---- identity GETs ---- #
        if u.startswith("GET STN NAME") or u.startswith("GET STATION_NAME"):
            return self._wrap(f"STN NAME = {self.station_name}")
        if u.startswith("GET FW_VER") or u.startswith("GET FW VER"):
            return self._wrap(f"FW_VER = {self.fw_ver}")
        if u.startswith("GET HW_VER") or u.startswith("GET HW VER"):
            return self._wrap("HW_VER = MOCK-HW-1")
        if u.startswith("GET TX FREQ"):
            return self._wrap("TX FREQ = 145110000")
        if u.startswith("GET RX FREQ"):
            return self._wrap("RX FREQ = 144510000")

        # ---- rf-affecting soft toggles (instant, no reset) ---- #
        if u == "SET RPTR ON":
            self.repeater = True
            return self._wrap("RPTR = ON")
        if u == "SET RPTR OFF":
            self.repeater = False
            return self._wrap("RPTR = OFF")
        if u.startswith("SET TX PWR"):
            self.set_power_count += 1
            try:
                self.last_set_power = int(u.split()[-1])
            except (ValueError, IndexError):
                self.last_set_power = None
            return self._wrap("TX PWR SET")

        # ---- reset-causing: DEFERRED RESET ---- #
        if u.startswith("SET STATION_DISABLE"):
            self.disable_toggle_count += 1
            state_on = u.endswith("ON")
            # enabled == NOT disabled
            self.enabled = not state_on
            self._arm_reboot()
            return self.prompt  # immediate RSS: prompt, reboot happens later
        if u == "RESET":
            self.reset_count += 1
            self._arm_reboot()
            return self.prompt

        # default: echo-style ack at current prompt
        return self._wrap()

    def _arm_reboot(self) -> None:
        """Return the prompt now, then go offline for ``deferred_reset_s``.

        On the first command *after* the reboot window, the controller has
        dropped back to the root ``]-O`` prompt (see ``_handle``), so the agent
        must re-enter RSS — exactly what the recovery sequence does.
        """
        self._reboot_until = self._clock() + self.deferred_reset_s
        self._reboot_pending = True
        self.prompt = "RSS:"  # the prompt that accompanies the deferred command
