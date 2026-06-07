"""quantar_agent — the Pi-side agent for the Quantar fleet.

Sole owner of the Quantar serial port, sole enforcement point of the verb
allowlist (defense in depth), and the MQTT phone-home / debug-API process.

Nothing in this package opens a serial port or a network socket at import
time. All side effects live inside functions / ``main()``.
"""

__version__ = "0.1.0"
