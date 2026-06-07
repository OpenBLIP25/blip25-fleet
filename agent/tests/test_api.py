"""Debug API tests — same validation path, localhost intent."""

from __future__ import annotations

from fastapi.testclient import TestClient

from quantar_agent.api import AppState, create_app
from quantar_agent.command_queue import CommandQueue
from quantar_agent.executor import CommandExecutor
from quantar_agent.protocol import QuantarProtocol
from quantar_agent.serial_backend import MockSerialBackend


def _client(catalog):
    backend = MockSerialBackend(deferred_reset_s=0.05)
    proto = QuantarProtocol(backend, cmd_timeout=1.0)
    proto.enter_rss()
    executor = CommandExecutor(proto, catalog, site="test", publish_event=lambda e: None)
    q = CommandQueue(catalog, executor, site="test")
    state = AppState(catalog, q, "test")
    return TestClient(create_app(state)), state, backend


def test_healthz(catalog):
    client, _, _ = _client(catalog)
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["ok"] is True


def test_verbs_lists_allowlist(catalog):
    client, _, _ = _client(catalog)
    r = client.get("/verbs")
    body = r.json()
    assert body["version"] == 3
    assert "station_disable" in body["verbs"]
    assert body["verbs"]["set_power"]["args"]["watts"]["max"] == 110


def test_post_cmd_read_only_runs_validation_path(catalog):
    client, _, _ = _client(catalog)
    # read-only verb is permitted and runs through the same validation path
    r = client.post("/cmd", json={"verb": "status"})
    assert r.status_code == 200
    assert r.json()["status"] == "ok"
    # alarms + rssi (also read-only) are permitted
    assert client.post("/cmd", json={"verb": "alarms"}).json()["status"] == "ok"
    assert client.post("/cmd", json={"verb": "rssi"}).json()["status"] == "ok"


def test_post_cmd_unknown_verb_rejected_403(catalog):
    client, _, _ = _client(catalog)
    r = client.post("/cmd", json={"verb": "nuke"})
    assert r.status_code == 403
    assert "read-only" in r.json()["detail"]


def test_post_cmd_state_changing_verbs_rejected_403(catalog):
    """FIX 4: the unauthenticated localhost debug API must NOT run any
    rf-affecting / reset-causing verb; they are rejected 403 before the queue."""
    client, state, backend = _client(catalog)
    for verb, args in [
        ("repeater_off", {}),
        ("reset", {}),
        ("station_disable", {"state": "on"}),
        ("set_power", {"watts": 50}),
    ]:
        r = client.post("/cmd", json={"verb": verb, "args": args})
        assert r.status_code == 403, verb
        assert "read-only" in r.json()["detail"]
    # none of them reached the queue / changed station state
    assert backend.repeater is True
    assert backend.reset_count == 0
    assert backend.disable_toggle_count == 0
    assert state.queue.last_result is None


def test_status_reports_queue_state(catalog):
    client, _, _ = _client(catalog)
    r = client.get("/status")
    body = r.json()
    assert body["queue_state"] == "IDLE"
    assert body["site"] == "test"
