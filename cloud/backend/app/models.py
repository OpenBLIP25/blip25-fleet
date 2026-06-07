"""Pydantic v2 models.

Three families:

* **Wire models** — byte-for-byte mirrors of ``SPEC.md`` §3. These MUST stay
  compatible with ``agent/quantar_agent/models.py``. Field names, nesting, and
  enums are copied directly from the SPEC; do not "improve" them here.
* **DB row models** — typed rows returned by ``app.db``.
* **API models** — request/response bodies for the FastAPI routes.

Importing this module has no side effects.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

# ---------------------------------------------------------------------------
# Wire models — SPEC §3 (mirror of the agent's models)
# ---------------------------------------------------------------------------


class WireBase(BaseModel):
    """Base for wire payloads: tolerate unknown forward-compatible fields."""

    model_config = ConfigDict(extra="ignore")


# --- 3.1 telemetry ---------------------------------------------------------


class StationBlock(WireBase):
    enabled: bool | None = None  # STATION_STATUS char[17] in 89AB
    repeater: bool | None = None  # STATION_STATUS char[18] bit 0x1
    pa_on: bool | None = None  # GET PA ON
    status_raw: str | None = None


class RfBlock(WireBase):
    rssi_dbm: float | None = None  # GET DSP RSSI
    ber: float | None = None
    tx_freq_hz: int | None = None
    rx_freq_hz: int | None = None
    tx_power_w: float | None = None  # ext wattmeter / metering, null if absent
    tx_power_pct: int | None = None


class PowerBlock(WireBase):
    v28: float | None = None
    v14: float | None = None
    v5: float | None = None
    batt_v: float | None = None
    charger_v: float | None = None


class TempBlock(WireBase):
    heatsink_c: float | None = None
    battery_c: float | None = None


class AlarmsBlock(WireBase):
    active: list[str] = Field(default_factory=list)
    count: int = 0
    raw: str | None = None


class Telemetry(WireBase):
    """``quantar/<site>/telemetry`` payload (SPEC §3.1)."""

    site: str
    ts: datetime
    seq: int
    uptime_s: int | None = None
    station: StationBlock = Field(default_factory=StationBlock)
    rf: RfBlock = Field(default_factory=RfBlock)
    power: PowerBlock = Field(default_factory=PowerBlock)
    temp: TempBlock = Field(default_factory=TempBlock)
    alarms: AlarmsBlock = Field(default_factory=AlarmsBlock)
    in_use: bool | None = None  # derived: rx busy / repeating right now


# --- 3.2 event -------------------------------------------------------------

EventKind = Literal[
    "in_use_start",
    "in_use_stop",
    "alarm_set",
    "alarm_clear",
    "reset_begin",
    "reset_complete",
    "reconnect",
    "config_change",
]


class Event(WireBase):
    """``quantar/<site>/event`` payload (SPEC §3.2)."""

    site: str
    ts: datetime
    kind: EventKind
    detail: dict[str, Any] = Field(default_factory=dict)


# --- status (SPEC §2 LWT/birth) -------------------------------------------

StatusState = Literal["online", "offline"]


class Status(WireBase):
    """``quantar/<site>/status`` payload (retained LWT/birth, SPEC §2)."""

    site: str
    state: StatusState
    ts: datetime
    agent_version: str | None = None
    verbs_version: int | None = None
    fw_ver: str | None = None
    station_name: str | None = None


# --- 3.3 alert -------------------------------------------------------------

AlertKind = Literal[
    "offline",
    "over_temp",
    "under_voltage",
    "alarm_active",
    "station_disabled",
]
AlertSeverity = Literal["critical", "warning"]


class Alert(WireBase):
    """``quantar/<site>/alert`` payload (retained, critical-only, SPEC §3.3)."""

    site: str
    ts: datetime
    severity: AlertSeverity
    kind: AlertKind
    active: bool
    value: float | None = None
    threshold: float | None = None
    message: str


# --- 3.4 cmd ---------------------------------------------------------------

CmdOrigin = Literal["slack", "api", "rule"]


class Cmd(WireBase):
    """``quantar/<site>/cmd`` payload (backend -> agent, SPEC §3.4)."""

    id: str  # uuid4, correlation id echoed in cmd/result
    ts: datetime
    verb: str
    args: dict[str, Any] = Field(default_factory=dict)
    actor: str
    origin: CmdOrigin
    reason: str = "manual"
    verbs_version: int
    nonce: str  # uuid4


# --- 3.5 cmd/result --------------------------------------------------------

ResultStatus = Literal["ok", "denied", "error", "timeout", "busy", "rejected"]


class CmdResult(WireBase):
    """``quantar/<site>/cmd/result`` payload (agent -> backend, SPEC §3.5)."""

    id: str  # uuid4 correlation id
    ts: datetime
    site: str
    verb: str
    status: ResultStatus
    detail: str | None = None
    result: dict[str, Any] = Field(default_factory=dict)
    latency_ms: int | None = None


# ---------------------------------------------------------------------------
# DB row models
# ---------------------------------------------------------------------------


class AuditDecision(StrEnum):
    """Outcome of the authorization decision step."""

    authorized = "authorized"
    denied = "denied"
    error = "error"
    result = "result"  # the append-only result row (NOT NULL `decision` in init.sql)


class ConfirmLevel(StrEnum):
    none = "none"
    confirm = "confirm"
    double_confirm = "double-confirm"


class AuditRow(BaseModel):
    """A single append-only audit row (SPEC §7 / security_model.md).

    Two row kinds share this table, keyed by ``cmd_id``:

    * a *decision* row (``decision`` set, ``result_status`` null), written
      pre-publish; and
    * a *result* row (``decision`` null, ``result_status`` set), appended when
      the cmd/result arrives. There is never an UPDATE: append-only.
    """

    id: int | None = None
    ts: datetime
    cmd_id: str
    actor: str
    actor_role: str | None = None
    origin: str
    site: str
    verb: str
    args_json: dict[str, Any] = Field(default_factory=dict)
    decision: AuditDecision | None = None
    deny_reason: str | None = None
    confirm_level: ConfirmLevel | None = None
    token_id: str | None = None
    result_status: ResultStatus | None = None
    result_detail: str | None = None
    latency_ms: int | None = None
    verbs_version: int | None = None
    source_ip: str | None = None


class SiteRow(BaseModel):
    """A site's last-known status + freshest telemetry timestamp."""

    site: str
    state: StatusState | None = None
    last_status_ts: datetime | None = None
    last_telemetry_ts: datetime | None = None
    agent_version: str | None = None
    verbs_version: int | None = None
    fw_ver: str | None = None
    station_name: str | None = None


# ---------------------------------------------------------------------------
# API request / response models
# ---------------------------------------------------------------------------


class CommandRequest(BaseModel):
    """``POST /command`` body — a programmatic authorized command request.

    Trust model (see _authenticate_caller in main.py): the asserted identity is
    bound to the credential, not the body. The generic API token is pinned to a
    fixed actor and ``actor`` here is IGNORED for it; only the trusted Slack relay
    token may assert a ``slack:<user>`` ``actor``. ``origin`` is always derived
    server-side from the caller's credential and is IGNORED if sent.
    """

    model_config = ConfigDict(extra="ignore")

    site: str
    verb: str
    args: dict[str, Any] = Field(default_factory=dict)
    # Only honored when the caller is the trusted Slack relay; ignored otherwise.
    actor: str | None = None
    # Server overrides this from the caller's credential; kept only for
    # backwards-compat of older clients (value is never trusted).
    origin: CmdOrigin | None = None
    reason: str = "manual"
    confirm: bool = False
    token: str | None = None  # double-confirm token (second submission)


class CommandResponse(BaseModel):
    """``POST /command`` response."""

    ok: bool
    status: ResultStatus | Literal["pending_confirm", "denied", "error"]
    cmd_id: str | None = None
    detail: str | None = None
    # set when a double-confirm token must be re-submitted
    confirm_required: bool = False
    confirm_token: str | None = None
    confirm_expires_in_s: float | None = None
    result: CmdResult | None = None
    deny_reason: str | None = None


class HealthResponse(BaseModel):
    ok: bool
    service: str
    version: str
    db: bool
    mqtt: bool
    verbs_version: int


class TelemetryQueryRow(BaseModel):
    """One recent telemetry sample (flattened for the API)."""

    site: str
    ts: datetime
    seq: int
    heatsink_c: float | None = None
    v28: float | None = None
    batt_v: float | None = None
    rssi_dbm: float | None = None
    enabled: bool | None = None
    repeater: bool | None = None
    in_use: bool | None = None
    alarms_count: int | None = None
