"""Quantar Fleet cloud backend (FastAPI).

Ingest MQTT telemetry/events/cmd-result into TimescaleDB, run the rules engine,
authorize and audit the command path, and serve Slack slash commands.

Nothing in this package opens a serial port, a network socket, or a DB
connection at import time. All side effects live inside functions / lifespan.
"""

__all__ = ["__version__"]

__version__ = "0.1.0"
