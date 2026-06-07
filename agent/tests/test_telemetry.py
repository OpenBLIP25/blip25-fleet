"""Telemetry poller tests: build, in_use edge, alarm edge, RESETTING skip."""

from __future__ import annotations

from quantar_agent.command_queue import CommandQueue, QueueState
from quantar_agent.executor import CommandExecutor
from quantar_agent.models import EventKind
from quantar_agent.protocol import QuantarProtocol
from quantar_agent.serial_backend import MockSerialBackend
from quantar_agent.telemetry import TelemetryPoller, parse_rap_metering


def _poller(catalog, backend, events, telems):
    proto = QuantarProtocol(backend, cmd_timeout=1.0)
    proto.enter_rss()
    executor = CommandExecutor(proto, catalog, site="test", publish_event=lambda e: None)
    q = CommandQueue(catalog, executor, site="test")
    poller = TelemetryPoller(
        proto, q, site="test",
        publish_telemetry=telems.append,
        publish_event=events.append,
        interval_s=0.01,
    )
    return poller, q


async def test_build_telemetry_from_mock(catalog):
    backend = MockSerialBackend(rssi_dbm=-117.0)
    backend.enabled = True
    backend.repeater = True
    events, telems = [], []
    poller, _ = _poller(catalog, backend, events, telems)
    tel = await poller.tick()
    assert tel is not None
    assert tel.site == "test"
    assert tel.station.enabled is True
    assert tel.station.repeater is True
    assert tel.rf.rssi_dbm == -117.0
    # power/temp unavailable -> null per SPEC
    assert tel.power.v28 is None
    assert tel.temp.heatsink_c is None
    assert telems[-1] is tel


async def test_in_use_edge_events(catalog):
    backend = MockSerialBackend()
    backend.in_use = False
    events, telems = [], []
    poller, _ = _poller(catalog, backend, events, telems)
    await poller.tick()  # establishes baseline in_use=False
    backend.in_use = True
    await poller.tick()  # rising edge -> in_use_start
    backend.in_use = False
    await poller.tick()  # falling edge -> in_use_stop
    kinds = [e.kind for e in events]
    assert EventKind.in_use_start in kinds
    assert EventKind.in_use_stop in kinds


async def test_alarm_edge_events(catalog):
    backend = MockSerialBackend()
    events, telems = [], []
    poller, _ = _poller(catalog, backend, events, telems)
    await poller.tick()  # no alarms
    backend.alarms_active = ["RX_SYNTH_LOCK"]
    await poller.tick()  # alarm_set
    backend.alarms_active = []
    await poller.tick()  # alarm_clear
    kinds = [e.kind for e in events]
    assert EventKind.alarm_set in kinds
    assert EventKind.alarm_clear in kinds


async def test_poller_skips_during_resetting(catalog):
    backend = MockSerialBackend()
    events, telems = [], []
    poller, q = _poller(catalog, backend, events, telems)
    q._state = QueueState.RESETTING  # simulate reset in progress
    tel = await poller.tick()
    assert tel is None
    assert telems == []


def test_parse_rap_metering_is_total_and_null():
    power, temp = parse_rap_metering(None)
    assert power.v28 is None and temp.heatsink_c is None
    power, temp = parse_rap_metering("garbage MET data")
    assert power.v5 is None
