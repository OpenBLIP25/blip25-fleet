"""Command parsing / client-side validation tests."""

from __future__ import annotations

import pytest

from quantar_slack.commands import ParseError, parse_command


def test_status_parses_site(catalog):
    cmd = parse_command("/status", "oviedo", catalog)
    assert cmd.verb == "status"
    assert cmd.site == "oviedo"
    assert cmd.args == {}


def test_status_requires_site(catalog):
    with pytest.raises(ParseError):
        parse_command("/status", "", catalog)


def test_invalid_site_slug_rejected(catalog):
    with pytest.raises(ParseError):
        parse_command("/status", "Oviedo!!", catalog)


def test_rptr_on_maps_to_repeater_on(catalog):
    cmd = parse_command("/rptr", "oviedo on", catalog)
    assert cmd.verb == "repeater_on"


def test_rptr_off_maps_to_repeater_off(catalog):
    cmd = parse_command("/rptr", "oviedo off", catalog)
    assert cmd.verb == "repeater_off"


def test_rptr_bad_state_rejected(catalog):
    with pytest.raises(ParseError):
        parse_command("/rptr", "oviedo maybe", catalog)


def test_power_parses_watts(catalog):
    cmd = parse_command("/power", "oviedo 50", catalog)
    assert cmd.verb == "set_power"
    assert cmd.args == {"watts": 50}


def test_power_out_of_range_rejected(catalog):
    # verbs.yaml: watts max 110
    with pytest.raises(ParseError):
        parse_command("/power", "oviedo 999", catalog)
    with pytest.raises(ParseError):
        parse_command("/power", "oviedo 0", catalog)


def test_power_non_int_rejected(catalog):
    with pytest.raises(ParseError):
        parse_command("/power", "oviedo loud", catalog)


def test_rssi_optional_args_clamped(catalog):
    # samples max 50, dwell max 10 -> clamped silently
    cmd = parse_command("/rssi", "oviedo 999 99", catalog)
    assert cmd.args["samples"] == 50
    assert cmd.args["dwell"] == 10


def test_disable_state_enum(catalog):
    cmd = parse_command("/disable", "oviedo on", catalog)
    assert cmd.verb == "station_disable"
    assert cmd.args == {"state": "on"}


def test_reset_parses(catalog):
    cmd = parse_command("/reset", "oviedo", catalog)
    assert cmd.verb == "reset"
    assert cmd.args == {}


def test_unknown_slash(catalog):
    with pytest.raises(ParseError):
        parse_command("/frobnicate", "oviedo", catalog)


def test_danger_levels_match_catalog(catalog):
    assert catalog.get("status").danger == "none"
    assert catalog.get("repeater_on").danger == "confirm"
    assert catalog.get("set_power").danger == "confirm"
    assert catalog.get("station_disable").danger == "double-confirm"
    assert catalog.get("reset").danger == "double-confirm"
    assert catalog.get("reset").needs_double_confirm is True
    assert catalog.get("repeater_on").needs_double_confirm is False
