"""Catalog loading + wire-model round-trip sanity (matches SPEC §3 / verbs.yaml)."""

from __future__ import annotations

import json

from app.models import Alert, Cmd, CmdResult, Event, Status, Telemetry


def test_catalog_loads_verbs_version_3(catalog):
    assert catalog.version == 3
    assert set(catalog.roles) == {"viewer", "operator", "admin"}
    assert catalog.roles["admin"] > catalog.roles["operator"] > catalog.roles["viewer"]
    # all eight verbs present (SPEC §4)
    assert set(catalog.verbs) == {
        "status", "rssi", "alarms",
        "repeater_on", "repeater_off", "set_power",
        "station_disable", "reset",
    }


def test_reset_causing_classification(catalog):
    assert catalog.verbs["reset"].is_reset_causing
    assert catalog.verbs["station_disable"].is_reset_causing
    assert not catalog.verbs["set_power"].is_reset_causing
    assert catalog.verbs["status"].is_read_only


def test_role_satisfies(catalog):
    reset = catalog.verbs["reset"]
    assert catalog.role_satisfies("admin", reset)
    assert not catalog.role_satisfies("operator", reset)
    assert not catalog.role_satisfies("nope", reset)


def test_telemetry_roundtrip_spec_example():
    payload = {
        "site": "oviedo",
        "ts": "2026-06-06T17:04:05Z",
        "seq": 4123,
        "uptime_s": 86400,
        "station": {"enabled": True, "repeater": True, "pa_on": True, "status_raw": "000401416fbf8b"},
        "rf": {"rssi_dbm": -120.7, "ber": 0.0, "tx_freq_hz": 145110000,
               "rx_freq_hz": 144510000, "tx_power_w": 95.0, "tx_power_pct": 100},
        "power": {"v28": 28.1, "v14": 13.8, "v5": 5.01, "batt_v": 13.6, "charger_v": 13.9},
        "temp": {"heatsink_c": 41.2, "battery_c": 25.0},
        "alarms": {"active": ["RX_SYNTH_LOCK"], "count": 1, "raw": "..."},
        "in_use": False,
    }
    t = Telemetry.model_validate(payload)
    assert t.station.enabled is True
    assert t.rf.rssi_dbm == -120.7
    assert t.alarms.active == ["RX_SYNTH_LOCK"]
    # re-serialises with the same field names
    again = json.loads(t.model_dump_json())
    assert again["station"]["repeater"] is True
    assert again["rf"]["tx_freq_hz"] == 145110000


def test_cmd_and_result_shapes():
    cmd = Cmd.model_validate({
        "id": "11111111-1111-1111-1111-111111111111",
        "ts": "2026-06-06T17:04:05Z",
        "verb": "repeater_off", "args": {},
        "actor": "slack:U0123", "origin": "slack", "reason": "manual",
        "verbs_version": 3, "nonce": "22222222-2222-2222-2222-222222222222",
    })
    assert cmd.verb == "repeater_off"
    res = CmdResult.model_validate({
        "id": cmd.id, "ts": "2026-06-06T17:04:05Z", "site": "oviedo",
        "verb": "repeater_off", "status": "ok", "detail": "RPTR=OFF",
        "result": {"repeater": "OFF"}, "latency_ms": 412,
    })
    assert res.status == "ok" and res.result["repeater"] == "OFF"


def test_event_and_status_and_alert_shapes():
    e = Event.model_validate({"site": "oviedo", "ts": "2026-06-06T17:04:05Z",
                              "kind": "in_use_start", "detail": {}})
    assert e.kind == "in_use_start"
    s = Status.model_validate({"site": "oviedo", "state": "online",
                               "ts": "2026-06-06T17:04:05Z", "verbs_version": 3})
    assert s.state == "online"
    a = Alert.model_validate({"site": "oviedo", "ts": "2026-06-06T17:04:05Z",
                              "severity": "critical", "kind": "over_temp", "active": True,
                              "value": 78.5, "threshold": 75.0, "message": "hot"})
    assert a.kind == "over_temp" and a.active is True
