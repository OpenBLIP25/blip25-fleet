"""MQTT client tests via NullTransport — no broker, asserts QoS/retain + dispatch."""

from __future__ import annotations

import json

from quantar_agent.models import (
    Alert,
    AlertKind,
    Event,
    EventKind,
    Severity,
    Telemetry,
)
from quantar_agent.mqtt_client import (
    MqttClient,
    MqttConfigView,
    NullTransport,
)


def _client(on_cmd=None):
    transport = NullTransport()
    cfg = MqttConfigView(
        host="x", port=8883, tls=False, ca_cert=None, client_cert=None,
        client_key=None, client_id="quantar-agent-test",
    )
    c = MqttClient(
        cfg, site="test", agent_version="0.1.0", verbs_version=3,
        on_cmd=on_cmd, transport=transport,
    )
    return c, transport


def test_lwt_registered_retained_offline():
    c, t = _client()
    c.connect()
    assert t.will is not None
    assert t.will.topic == "quantar/test/status"
    assert t.will.retain is True and t.will.qos == 1
    assert json.loads(t.will.payload)["state"] == "offline"


def test_birth_published_online_retained_with_versions():
    c, t = _client()
    c.set_identity(fw_ver="R20.06.02", station_name="TEST")
    c.connect()
    births = [p for p in t.published if p.topic == "quantar/test/status"]
    assert births, "birth must be published on connect"
    birth = births[-1]
    assert birth.retain is True and birth.qos == 1
    d = json.loads(birth.payload)
    assert d["state"] == "online"
    assert d["agent_version"] == "0.1.0"
    assert d["verbs_version"] == 3
    assert d["fw_ver"] == "R20.06.02"
    assert d["station_name"] == "TEST"


def test_subscribes_to_cmd_on_connect():
    c, t = _client()
    c.connect()
    assert ("quantar/test/cmd", 1) in t.subscriptions


def test_publish_qos_retain_matches_spec():
    c, t = _client()
    c.connect()
    t.published.clear()

    c.publish_telemetry(Telemetry(site="test", seq=1))
    c.publish_event(Event(site="test", kind=EventKind.reconnect))
    c.publish_alert(
        Alert(site="test", severity=Severity.critical, kind=AlertKind.over_temp,
              active=True, message="hot")
    )

    by_topic = {p.topic: p for p in t.published}
    assert by_topic["quantar/test/telemetry"].qos == 0
    assert by_topic["quantar/test/telemetry"].retain is False
    assert by_topic["quantar/test/event"].qos == 1
    assert by_topic["quantar/test/event"].retain is False
    assert by_topic["quantar/test/alert"].qos == 1
    assert by_topic["quantar/test/alert"].retain is True


def test_inbound_cmd_dispatched_to_callback():
    seen = []
    c, t = _client(on_cmd=seen.append)
    c.connect()
    t.feed("quantar/test/cmd", '{"verb":"status"}')
    assert seen == ['{"verb":"status"}']
    # messages on other topics are ignored
    t.feed("quantar/test/telemetry", "nope")
    assert seen == ['{"verb":"status"}']


def test_offline_publish_on_shutdown():
    c, t = _client()
    c.connect()
    t.published.clear()
    c.publish_offline()
    p = t.published[-1]
    assert p.topic == "quantar/test/status" and p.retain is True
    assert json.loads(p.payload)["state"] == "offline"


def test_reconnect_loop_does_not_churn_while_connected():
    """Regression: the backstop reconnect loop must NOT reconnect a healthy
    connection (the old version called reconnect() every interval, causing a
    connect/disconnect storm). It should act only when disconnected."""
    import threading
    import time

    class CountingNull(NullTransport):
        def __init__(self):
            super().__init__()
            self.reconnects = 0

        def reconnect(self):
            self.reconnects += 1
            super().reconnect()

    t = CountingNull()
    cfg = MqttConfigView(
        host="x", port=8883, tls=False, ca_cert=None, client_cert=None,
        client_key=None, client_id="quantar-agent-test", reconnect_min_s=0.02,
    )
    c = MqttClient(cfg, site="test", agent_version="0.1.0", verbs_version=3, transport=t)
    c.connect()  # NullTransport fires on_connect -> _connected = True
    th = threading.Thread(target=c.reconnect_loop, daemon=True)
    th.start()
    time.sleep(0.15)
    assert t.reconnects == 0, "reconnect loop churned a healthy connection"

    c._on_disconnect()  # simulate a dropped connection
    time.sleep(0.15)
    c.disconnect()
    th.join(timeout=1)
    assert t.reconnects >= 1, "reconnect loop did not recover after a drop"
