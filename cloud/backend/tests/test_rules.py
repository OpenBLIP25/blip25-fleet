"""Tests for the rules engine: thresholds, hysteresis, retained alert latches."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.config import Thresholds
from app.models import Status, Telemetry
from app.rules import RulesEngine


class SpySink:
    def __init__(self) -> None:
        self.published: list = []
        self.stored: list = []
        self.notified: list = []

    async def publish_alert(self, alert) -> None:
        self.published.append(alert)

    async def store_alert(self, alert) -> None:
        self.stored.append(alert)

    async def notify_slack(self, alert) -> None:
        self.notified.append(alert)


def _tel(**over) -> Telemetry:
    base = {
        "site": "oviedo",
        "ts": datetime.now(tz=UTC),
        "seq": 1,
        "temp": {"heatsink_c": 40.0},
        "power": {"v28": 28.0, "v14": 13.8, "v5": 5.4, "batt_v": 13.6},
        "station": {"enabled": True, "repeater": True},
        "alarms": {"active": [], "count": 0},
    }
    base.update(over)
    return Telemetry.model_validate(base)


@pytest.fixture
def sink() -> SpySink:
    return SpySink()


@pytest.fixture
def rules(sink) -> RulesEngine:
    return RulesEngine(thresholds=Thresholds(), sink=sink)


async def test_over_temp_trip_and_clear_hysteresis(rules, sink):
    # below trip -> no alert
    await rules.evaluate_telemetry(_tel(temp={"heatsink_c": 60.0}))
    assert sink.published == []
    # cross trip (>=75) -> trip
    await rules.evaluate_telemetry(_tel(temp={"heatsink_c": 76.0}))
    assert len(sink.published) == 1
    assert sink.published[-1].kind == "over_temp"
    assert sink.published[-1].active is True
    # 72C is below trip but above clear(70) -> stays latched, no new edge
    await rules.evaluate_telemetry(_tel(temp={"heatsink_c": 72.0}))
    assert len(sink.published) == 1
    # drop below clear -> clears
    await rules.evaluate_telemetry(_tel(temp={"heatsink_c": 69.0}))
    assert len(sink.published) == 2
    assert sink.published[-1].active is False


async def test_over_temp_no_duplicate_publish_while_tripped(rules, sink):
    await rules.evaluate_telemetry(_tel(temp={"heatsink_c": 80.0}))
    await rules.evaluate_telemetry(_tel(temp={"heatsink_c": 81.0}))
    await rules.evaluate_telemetry(_tel(temp={"heatsink_c": 82.0}))
    # only the first crossing publishes an edge
    assert len([a for a in sink.published if a.kind == "over_temp"]) == 1


async def test_under_voltage_trip(rules, sink):
    await rules.evaluate_telemetry(_tel(power={"v28": 24.0, "v14": 13.8, "v5": 5.0, "batt_v": 13.6}))
    uv = [a for a in sink.published if a.kind == "under_voltage"]
    assert len(uv) == 1 and uv[0].active is True


async def test_under_voltage_clear_requires_margin(rules, sink):
    # all other rails comfortably above min+margin throughout
    healthy = {"v14": 13.8, "v5": 5.4, "batt_v": 13.6}
    # trip at 24V (min 25)
    await rules.evaluate_telemetry(_tel(power={"v28": 24.0, **healthy}))
    # 25.2V is above min but below min+margin(25.5) -> stays latched
    await rules.evaluate_telemetry(_tel(power={"v28": 25.2, **healthy}))
    assert len([a for a in sink.published if a.kind == "under_voltage"]) == 1
    # 25.6V (> 25.5) with every rail clear -> clears
    await rules.evaluate_telemetry(_tel(power={"v28": 25.6, **healthy}))
    uv = [a for a in sink.published if a.kind == "under_voltage"]
    assert uv[-1].active is False


async def test_alarm_active_trip_and_clear(rules, sink):
    await rules.evaluate_telemetry(_tel(alarms={"active": ["RX_SYNTH_LOCK"], "count": 1}))
    assert rules.is_active("oviedo", "alarm_active")
    await rules.evaluate_telemetry(_tel(alarms={"active": [], "count": 0}))
    assert not rules.is_active("oviedo", "alarm_active")


async def test_station_disabled_alert(rules, sink):
    await rules.evaluate_telemetry(_tel(station={"enabled": False, "repeater": False}))
    assert rules.is_active("oviedo", "station_disabled")
    sd = [a for a in sink.published if a.kind == "station_disabled"]
    assert sd[-1].severity == "critical"


async def test_offline_alert_from_status(rules, sink):
    s_off = Status.model_validate(
        {"site": "oviedo", "state": "offline", "ts": datetime.now(tz=UTC)}
    )
    await rules.evaluate_status(s_off)
    assert rules.is_active("oviedo", "offline")
    off = [a for a in sink.published if a.kind == "offline"]
    assert off[-1].active is True and off[-1].severity == "critical"
    # back online clears it
    s_on = Status.model_validate(
        {"site": "oviedo", "state": "online", "ts": datetime.now(tz=UTC)}
    )
    await rules.evaluate_status(s_on)
    assert not rules.is_active("oviedo", "offline")


async def test_alert_published_stored_and_notified(rules, sink):
    await rules.evaluate_telemetry(_tel(temp={"heatsink_c": 99.0}))
    assert len(sink.published) == 1
    assert len(sink.stored) == 1
    assert len(sink.notified) == 1
