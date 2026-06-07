"""Pydantic v2 wire models — the SPEC §3 payload schemas, field-for-field.

These models are the *canonical* shape of the JSON published on MQTT. They are
mirrored byte-compatibly in ``cloud/backend/app/models.py`` (SPEC §3 header).

Rules baked in here so the wire stays SPEC-correct:
  * timestamps are RFC-3339 UTC with a trailing ``Z`` (helper :func:`utc_now`);
  * unavailable numeric fields are ``null``, never omitted-as-0 — every optional
    numeric defaults to ``None`` and is always serialised (no ``exclude_none``);
  * ``.model_dump_json()`` produces SPEC-shaped JSON directly.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field


def utc_now() -> str:
    """RFC-3339 UTC timestamp with a ``Z`` suffix, e.g. ``2026-06-06T17:04:05Z``."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- #
# Enums                                                                       #
# --------------------------------------------------------------------------- #
class StatusState(str, Enum):
    """Birth/LWT state on ``quantar/<site>/status`` (SPEC §2)."""

    online = "online"
    offline = "offline"


class EventKind(str, Enum):
    """``event.kind`` (SPEC §3.2)."""

    in_use_start = "in_use_start"
    in_use_stop = "in_use_stop"
    alarm_set = "alarm_set"
    alarm_clear = "alarm_clear"
    reset_begin = "reset_begin"
    reset_complete = "reset_complete"
    reconnect = "reconnect"
    config_change = "config_change"


class AlertKind(str, Enum):
    """``alert.kind`` (SPEC §3.3)."""

    offline = "offline"
    over_temp = "over_temp"
    under_voltage = "under_voltage"
    alarm_active = "alarm_active"
    station_disabled = "station_disabled"


class Severity(str, Enum):
    """``alert.severity`` (SPEC §3.3)."""

    critical = "critical"
    warning = "warning"


class CommandStatus(str, Enum):
    """``cmd/result.status`` (SPEC §3.5)."""

    ok = "ok"
    denied = "denied"
    error = "error"
    timeout = "timeout"
    busy = "busy"
    rejected = "rejected"


class CommandOrigin(str, Enum):
    """``cmd.origin`` (SPEC §3.4)."""

    slack = "slack"
    api = "api"
    rule = "rule"


# --------------------------------------------------------------------------- #
# Telemetry sub-objects (SPEC §3.1)                                           #
# --------------------------------------------------------------------------- #
class StationState(BaseModel):
    """``telemetry.station`` — decoded STATION_STATUS + PA on."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None  # STATION_STATUS char[17] in 89AB
    repeater: bool | None = None  # STATION_STATUS char[18] bit 0x1
    pa_on: bool | None = None  # GET PA ON
    status_raw: str | None = None


class Rf(BaseModel):
    """``telemetry.rf``."""

    model_config = ConfigDict(extra="forbid")

    rssi_dbm: float | None = None  # GET DSP RSSI
    ber: float | None = None
    tx_freq_hz: int | None = None
    rx_freq_hz: int | None = None
    tx_power_w: float | None = None  # ext wattmeter / metering, null if absent
    tx_power_pct: int | None = None


class Power(BaseModel):
    """``telemetry.power`` — RAP metering rails (volts)."""

    model_config = ConfigDict(extra="forbid")

    v28: float | None = None
    v14: float | None = None
    v5: float | None = None
    batt_v: float | None = None
    charger_v: float | None = None


class Temp(BaseModel):
    """``telemetry.temp`` — degrees Celsius."""

    model_config = ConfigDict(extra="forbid")

    heatsink_c: float | None = None
    battery_c: float | None = None


class Alarms(BaseModel):
    """``telemetry.alarms`` — decoded ALARM RD report."""

    model_config = ConfigDict(extra="forbid")

    active: list[str] = Field(default_factory=list)
    count: int = 0
    raw: str | None = None


class Telemetry(BaseModel):
    """``quantar/<site>/telemetry`` (SPEC §3.1)."""

    model_config = ConfigDict(extra="forbid")

    site: str
    ts: str = Field(default_factory=utc_now)
    seq: int
    uptime_s: int | None = None
    station: StationState = Field(default_factory=StationState)
    rf: Rf = Field(default_factory=Rf)
    power: Power = Field(default_factory=Power)
    temp: Temp = Field(default_factory=Temp)
    alarms: Alarms = Field(default_factory=Alarms)
    in_use: bool = False  # derived: rx busy / repeating right now


# --------------------------------------------------------------------------- #
# status (birth / LWT)                                                        #
# --------------------------------------------------------------------------- #
class StatusMessage(BaseModel):
    """``quantar/<site>/status`` retained birth/LWT (SPEC §2).

    LWT carries only ``site``/``state``/``ts``; birth additionally carries the
    identity fields. Identity fields are therefore optional.
    """

    model_config = ConfigDict(extra="forbid")

    site: str
    state: StatusState
    ts: str = Field(default_factory=utc_now)
    agent_version: str | None = None
    verbs_version: int | None = None
    fw_ver: str | None = None
    station_name: str | None = None


# --------------------------------------------------------------------------- #
# event (SPEC §3.2)                                                           #
# --------------------------------------------------------------------------- #
class Event(BaseModel):
    """``quantar/<site>/event``."""

    model_config = ConfigDict(extra="forbid")

    site: str
    ts: str = Field(default_factory=utc_now)
    kind: EventKind
    detail: dict = Field(default_factory=dict)


# --------------------------------------------------------------------------- #
# alert (SPEC §3.3)                                                           #
# --------------------------------------------------------------------------- #
class Alert(BaseModel):
    """``quantar/<site>/alert`` (retained, critical-only)."""

    model_config = ConfigDict(extra="forbid")

    site: str
    ts: str = Field(default_factory=utc_now)
    severity: Severity
    kind: AlertKind
    active: bool
    value: float | None = None
    threshold: float | None = None
    message: str


# --------------------------------------------------------------------------- #
# cmd (SPEC §3.4)                                                             #
# --------------------------------------------------------------------------- #
class Command(BaseModel):
    """``quantar/<site>/cmd`` (backend → agent)."""

    model_config = ConfigDict(extra="forbid")

    id: str
    ts: str
    verb: str
    args: dict = Field(default_factory=dict)
    actor: str
    origin: CommandOrigin
    reason: str | None = None
    verbs_version: int
    nonce: str


# --------------------------------------------------------------------------- #
# cmd/result (SPEC §3.5)                                                      #
# --------------------------------------------------------------------------- #
class CommandResult(BaseModel):
    """``quantar/<site>/cmd/result`` (agent → backend)."""

    model_config = ConfigDict(extra="forbid")

    id: str
    ts: str = Field(default_factory=utc_now)
    site: str
    verb: str
    status: CommandStatus
    detail: str | None = None
    result: dict = Field(default_factory=dict)
    latency_ms: int | None = None
