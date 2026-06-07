"""Wire model tests — SPEC §3 shape fidelity."""

from __future__ import annotations

import json
import re

from quantar_agent.models import (
    Alarms,
    Alert,
    AlertKind,
    Command,
    CommandResult,
    CommandStatus,
    Event,
    EventKind,
    Rf,
    Severity,
    StationState,
    StatusMessage,
    StatusState,
    Telemetry,
    utc_now,
)

_RFC3339 = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def test_utc_now_is_rfc3339_z():
    assert _RFC3339.match(utc_now())


def test_telemetry_shape_matches_spec():
    t = Telemetry(
        site="oviedo",
        seq=4123,
        uptime_s=86400,
        station=StationState(
            enabled=True, repeater=True, pa_on=True, status_raw="000401416fbf8b"
        ),
        rf=Rf(
            rssi_dbm=-120.7,
            ber=0.0,
            tx_freq_hz=145110000,
            rx_freq_hz=144510000,
            tx_power_w=95.0,
            tx_power_pct=100,
        ),
        alarms=Alarms(active=["RX_SYNTH_LOCK"], count=1, raw="..."),
        in_use=False,
    )
    d = json.loads(t.model_dump_json())
    assert set(d) == {
        "site", "ts", "seq", "uptime_s", "station", "rf", "power", "temp",
        "alarms", "in_use",
    }
    assert set(d["station"]) == {"enabled", "repeater", "pa_on", "status_raw"}
    assert set(d["rf"]) == {
        "rssi_dbm", "ber", "tx_freq_hz", "rx_freq_hz", "tx_power_w", "tx_power_pct"
    }
    assert set(d["power"]) == {"v28", "v14", "v5", "batt_v", "charger_v"}
    assert set(d["temp"]) == {"heatsink_c", "battery_c"}
    assert set(d["alarms"]) == {"active", "count", "raw"}


def test_unavailable_numeric_is_null_not_zero():
    # SPEC: unknown numeric -> null, never omitted-as-0.
    t = Telemetry(site="oviedo", seq=1)
    d = json.loads(t.model_dump_json())
    assert d["power"]["v28"] is None
    assert d["temp"]["heatsink_c"] is None
    assert d["rf"]["rssi_dbm"] is None
    assert d["uptime_s"] is None


def test_status_birth_and_lwt():
    lwt = StatusMessage(site="oviedo", state=StatusState.offline)
    d = json.loads(lwt.model_dump_json())
    assert d["state"] == "offline"
    birth = StatusMessage(
        site="oviedo",
        state=StatusState.online,
        agent_version="0.1.0",
        verbs_version=3,
        fw_ver="R20.06.02",
        station_name="OVIEDO",
    )
    d = json.loads(birth.model_dump_json())
    assert d["state"] == "online"
    assert d["verbs_version"] == 3


def test_event_kinds():
    e = Event(site="oviedo", kind=EventKind.in_use_start, detail={})
    assert json.loads(e.model_dump_json())["kind"] == "in_use_start"


def test_alert_shape():
    a = Alert(
        site="oviedo",
        severity=Severity.critical,
        kind=AlertKind.over_temp,
        active=True,
        value=78.5,
        threshold=75.0,
        message="Heatsink 78.5C exceeds 75C",
    )
    d = json.loads(a.model_dump_json())
    assert set(d) == {
        "site", "ts", "severity", "kind", "active", "value", "threshold", "message"
    }


def test_command_parse_from_spec_payload():
    payload = {
        "id": "11111111-1111-1111-1111-111111111111",
        "ts": "2026-06-06T17:04:05Z",
        "verb": "repeater_off",
        "args": {},
        "actor": "slack:U0123",
        "origin": "slack",
        "reason": "manual",
        "verbs_version": 3,
        "nonce": "22222222-2222-2222-2222-222222222222",
    }
    cmd = Command.model_validate(payload)
    assert cmd.verb == "repeater_off"
    assert cmd.origin.value == "slack"


def test_command_result_shape():
    r = CommandResult(
        id="x",
        site="oviedo",
        verb="repeater_off",
        status=CommandStatus.ok,
        detail="RPTR=OFF",
        result={"repeater": "OFF"},
        latency_ms=412,
    )
    d = json.loads(r.model_dump_json())
    assert set(d) == {
        "id", "ts", "site", "verb", "status", "detail", "result", "latency_ms"
    }
    assert d["status"] == "ok"
