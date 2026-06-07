"""PySerialBackend networked-transport (pyserial URL) support.

Uses the in-memory ``loop://`` handler so no hardware or network is needed. This
covers the code path that lets the collector reach the radio over the network
(``socket://host:port`` for ser2net raw, ``rfc2217://`` for RFC2217), which is
the "COM-to-Ethernet adapter / collector in another rack" deployment.
"""

from __future__ import annotations

from quantar_agent.serial_backend import PySerialBackend


def test_url_transport_opens_and_round_trips():
    # loop:// is a real pyserial URL backend (in-memory echo).
    b = PySerialBackend("loop://")
    try:
        assert b._url is True  # routed through serial_for_url, not Serial(device)
        # loopback returns whatever we wrote; read_until_prompt must surface it
        # and detect the trailing RSS: prompt.
        b.write(b" STN NAME = OVIEDO\r\nRSS:")
        out = b.read_until_prompt(1.0)
        assert "RSS:" in out
        assert "OVIEDO" in out
    finally:
        b.close()


def test_url_detection_flag_for_socket_scheme(monkeypatch):
    # Confirm a socket:// port is treated as a URL (routed to serial_for_url),
    # without needing a live ser2net: stub serial_for_url to a tiny fake.
    import quantar_agent.serial_backend as sb

    captured = {}

    class _Fake:
        def __init__(self):
            self.dtr = False
            self.rts = False

        def reset_input_buffer(self):
            captured["reset"] = True

        def close(self):
            pass

    import serial

    def fake_for_url(url, **kw):
        captured["url"] = url
        captured["kw"] = kw
        return _Fake()

    monkeypatch.setattr(serial, "serial_for_url", fake_for_url)
    b = PySerialBackend("socket://10.0.0.5:5901", baud=9600)
    assert b._url is True
    assert captured["url"] == "socket://10.0.0.5:5901"
    assert captured["kw"]["baudrate"] == 9600
    assert captured["reset"] is True
    b.close()
