"""Allowlist enforcement tests — the safety contract."""

from __future__ import annotations

import pytest

from quantar_agent.catalog import ArgError, load_catalog


def test_loads_version_3_and_eight_verbs(catalog):
    assert catalog.version == 3
    assert set(catalog.verbs) == {
        "status",
        "rssi",
        "alarms",
        "repeater_on",
        "repeater_off",
        "set_power",
        "station_disable",
        "reset",
    }


def test_is_allowed_rejects_unknown_verb(catalog):
    assert catalog.is_allowed("status")
    assert not catalog.is_allowed("nuke")
    assert not catalog.is_allowed("SET FREQ")
    assert not catalog.is_allowed("")


def test_get_unknown_verb_raises(catalog):
    with pytest.raises(ArgError):
        catalog.get("definitely_not_a_verb")


def test_render_no_arg_verbs(catalog):
    assert catalog.render_command("status", {}) == "GET STATION_STATUS 4"
    assert catalog.render_command("alarms", {}) == "ALARM RD"
    assert catalog.render_command("repeater_on", {}) == "SET RPTR ON"
    assert catalog.render_command("repeater_off", {}) == "SET RPTR OFF"
    assert catalog.render_command("reset", {}) == "RESET"


def test_rssi_defaults_and_render(catalog):
    # defaults fill in samples=1 dwell=1
    assert catalog.render_command("rssi", {}) == "GET DSP RSSI 1 1 SHORT"
    assert catalog.render_command("rssi", {"samples": 10, "dwell": 5}) == (
        "GET DSP RSSI 10 5 SHORT"
    )


def test_rssi_range_enforced(catalog):
    with pytest.raises(ArgError):
        catalog.validate_args("rssi", {"samples": 0})  # below min 1
    with pytest.raises(ArgError):
        catalog.validate_args("rssi", {"samples": 51})  # above max 50
    with pytest.raises(ArgError):
        catalog.validate_args("rssi", {"dwell": 11})  # above max 10


def test_set_power_range_and_render(catalog):
    assert catalog.render_command("set_power", {"watts": 95}) == "SET TX PWR 95"
    with pytest.raises(ArgError):
        catalog.validate_args("set_power", {"watts": 0})
    with pytest.raises(ArgError):
        catalog.validate_args("set_power", {"watts": 111})


def test_set_power_missing_required_arg(catalog):
    # set_power has no default for watts -> required.
    with pytest.raises(ArgError):
        catalog.validate_args("set_power", {})


def test_station_disable_enum_transform_upper(catalog):
    # enum values are lowercase on/off; transform: upper -> rendered uppercase.
    assert catalog.render_command("station_disable", {"state": "on"}) == (
        "SET STATION_DISABLE ON"
    )
    assert catalog.render_command("station_disable", {"state": "OFF"}) == (
        "SET STATION_DISABLE OFF"
    )


def test_station_disable_enum_rejects_bad_value(catalog):
    with pytest.raises(ArgError):
        catalog.validate_args("station_disable", {"state": "maybe"})


def test_unknown_arg_rejected(catalog):
    with pytest.raises(ArgError):
        catalog.validate_args("status", {"surprise": 1})
    with pytest.raises(ArgError):
        catalog.validate_args("repeater_on", {"extra": True})


def test_int_arg_rejects_float_and_bool(catalog):
    with pytest.raises(ArgError):
        catalog.validate_args("set_power", {"watts": 95.5})
    with pytest.raises(ArgError):
        catalog.validate_args("set_power", {"watts": True})


def test_reset_causing_flags(catalog):
    assert catalog.get("station_disable").is_reset_causing
    assert catalog.get("station_disable").reset_recovery
    assert catalog.get("station_disable").deferred_reset_s == 12
    assert catalog.get("reset").is_reset_causing
    assert catalog.get("reset").deferred_reset_s == 40
    assert not catalog.get("repeater_on").is_reset_causing


def test_missing_catalog_path_raises(tmp_path):
    from quantar_agent.catalog import CatalogError

    with pytest.raises(CatalogError):
        load_catalog(tmp_path / "nope.yaml")
