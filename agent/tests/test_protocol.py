"""Prompt state machine + decoder tests against MockSerialBackend."""

from __future__ import annotations

from quantar_agent.protocol import QuantarProtocol
from quantar_agent.serial_backend import MockSerialBackend


def test_goto_root_and_enter_rss():
    b = MockSerialBackend()
    p = QuantarProtocol(b, cmd_timeout=1.0)
    p.goto_root()
    assert b.prompt == "]-O"
    p.enter_rss()
    assert b.prompt == "RSS:"
    assert b.echo_on is False  # PCTL -ECHO OFF was honored


def test_station_status_enabled_repeater_decode(protocol, mock_backend):
    mock_backend.enabled = True
    mock_backend.repeater = True
    st = protocol.station_status()
    assert st.enabled is True
    assert st.repeater is True
    # char[17] should be in 89AB; char[18] bit0 set
    assert st.raw[17] in "89AB"
    assert int(st.raw[18], 16) & 0x1


def test_station_status_disabled_decode(protocol, mock_backend):
    mock_backend.enabled = False
    st = protocol.station_status()
    assert st.enabled is False
    assert st.raw[17] in "CDEF"


def test_set_rptr_toggles_instantly(protocol, mock_backend):
    protocol.cmd("SET RPTR OFF")
    assert mock_backend.repeater is False
    assert protocol.station_status().repeater is False
    protocol.cmd("SET RPTR ON")
    assert mock_backend.repeater is True
    assert protocol.station_status().repeater is True


def test_rssi_decode(protocol, mock_backend):
    mock_backend.rssi_dbm = -119.3
    assert protocol.rssi() == -119.3


def test_pa_on_decode(protocol, mock_backend):
    mock_backend.pa_on = True
    assert protocol.pa_on() is True
    mock_backend.pa_on = False
    assert protocol.pa_on() is False


def test_alarms_decode(protocol, mock_backend):
    assert protocol.alarms()[0] == []  # no active alarms
    mock_backend.alarms_active = ["RX_SYNTH_LOCK", "PA_TEMP"]
    active, raw = protocol.alarms()
    assert "RX_SYNTH_LOCK" in active
    assert "PA_TEMP" in active
    assert "ALARM" in raw.upper()


def test_in_use_bit_decode(protocol, mock_backend):
    mock_backend.in_use = False
    assert protocol.in_use() is False
    mock_backend.in_use = True
    assert protocol.in_use() is True


def test_identity_reads(protocol, mock_backend):
    ident = protocol.identity()
    assert ident["station_name"] == mock_backend.station_name
    assert ident["fw_ver"] == mock_backend.fw_ver
