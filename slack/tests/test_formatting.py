"""Block Kit / formatting tests (pure functions, offline)."""

from __future__ import annotations

import json

from quantar_slack import formatting


def _text_of(blocks: list[dict]) -> str:
    """Flatten all text in a block list for easy assertions."""
    parts: list[str] = []
    for b in blocks:
        if "text" in b and isinstance(b["text"], dict):
            parts.append(b["text"].get("text", ""))
        for f in b.get("fields", []):
            parts.append(f.get("text", ""))
        for el in b.get("elements", []):
            if isinstance(el, dict):
                t = el.get("text", "")
                if isinstance(t, dict):
                    parts.append(t.get("text", ""))
                elif isinstance(t, str):
                    parts.append(t)
    return "\n".join(parts)


def test_status_card_renders_fields():
    result = {
        "station": {"enabled": True, "repeater": True, "pa_on": False, "status_raw": "00040141"}
    }
    blocks = formatting.status_card("oviedo", result, "detail line")
    txt = _text_of(blocks)
    assert "oviedo" in txt
    assert "Repeater" in txt
    assert "00040141" in txt


def test_status_card_handles_nulls():
    blocks = formatting.status_card("oviedo", {"station": {}})
    txt = _text_of(blocks)
    assert "n/a" in txt


def test_rssi_card():
    blocks = formatting.rssi_card("oviedo", {"rssi_dbm": -120.7})
    assert "-120.7 dBm" in _text_of(blocks)


def test_alarms_card_active_and_clear():
    active = formatting.alarms_card("oviedo", {"alarms": {"active": ["RX_SYNTH_LOCK"]}})
    assert "RX_SYNTH_LOCK" in _text_of(active)
    none = formatting.alarms_card("oviedo", {"alarms": {"active": []}})
    assert "no active alarms" in _text_of(none)


def test_single_confirm_dialog_button_payload():
    blocks = formatting.single_confirm_dialog(
        site="oviedo",
        verb="set_power",
        args={"watts": 50},
        min_role="operator",
        klass="rf-affecting",
    )
    actions = next(b for b in blocks if b["type"] == "actions")
    confirm_btn = next(
        e for e in actions["elements"] if e["action_id"] == formatting.ACTION_CONFIRM_SINGLE
    )
    payload = json.loads(confirm_btn["value"])
    assert payload == {
        "site": "oviedo",
        "verb": "set_power",
        "args": {"watts": 50},
        "level": "single",
    }
    # Single confirm carries NO token.
    assert "token" not in payload


def test_double_confirm_dialog_carries_token():
    blocks = formatting.double_confirm_dialog(
        site="oviedo",
        verb="reset",
        args={},
        token="TOK-123",
        min_role="admin",
        klass="reset-causing",
        expires_at="2026-06-06T17:10:00Z",
    )
    actions = next(b for b in blocks if b["type"] == "actions")
    confirm_btn = next(
        e for e in actions["elements"] if e["action_id"] == formatting.ACTION_CONFIRM_DOUBLE
    )
    payload = json.loads(confirm_btn["value"])
    assert payload["token"] == "TOK-123"
    assert payload["level"] == "double"
    assert confirm_btn["style"] == "danger"
    assert "OFF AIR" in _text_of(blocks)


def test_alert_message_critical_trip():
    alert = {
        "site": "oviedo",
        "severity": "critical",
        "kind": "over_temp",
        "active": True,
        "value": 78.5,
        "threshold": 75.0,
        "message": "Heatsink 78.5C exceeds 75C",
    }
    blocks = formatting.alert_message(alert)
    txt = _text_of(blocks)
    assert "CRITICAL" in txt
    assert "Over temperature" in txt
    assert "78.5" in txt


def test_alert_message_clear():
    alert = {"site": "oviedo", "kind": "over_temp", "active": False, "message": "back to normal"}
    txt = _text_of(formatting.alert_message(alert))
    assert "CLEARED" in txt


def test_offline_alert_label():
    alert = {"site": "oviedo", "kind": "offline", "active": True, "severity": "critical"}
    assert "Station offline" in _text_of(formatting.alert_message(alert))


def test_in_use_message():
    assert "in use" in _text_of(formatting.in_use_message("oviedo", True))
    assert "idle" in _text_of(formatting.in_use_message("oviedo", False))
