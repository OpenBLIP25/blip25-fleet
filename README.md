# Quantar Fleet

Turn a fleet of deployed Motorola Quantar repeaters into a managed IoT fleet:
each site's Raspberry Pi owns the serial link and phones home over MQTT/TLS to a
Proxmox hub (TimescaleDB + Grafana + a FastAPI backend), with Slack for alerts
and a small set of safety-gated commands, and Home Assistant as an additive
critical-alert subscriber.

> The radio is a **safety-critical RF transmitter**. This repo never opens a real
> serial port outside of explicit, interactive hardware sessions — the serial
> backend is mockable and all automated tests run against the mock. Control is
> restricted to a **verb allowlist** (`catalog/verbs.yaml`); there is no raw
> command passthrough.

## Read these first
* [`SPEC.md`](SPEC.md) — the integration contract (MQTT topics + payloads + verbs).
* [`docs/architecture.md`](docs/architecture.md) — how the pieces fit.
* [`docs/security_model.md`](docs/security_model.md) — authz + audit + allowlist.
* [`docs/mqtt_topics.md`](docs/mqtt_topics.md) — topic design + Home Assistant bridge.
* [`CATALOG.md`](CATALOG.md) — full, safety-tagged Quantar command/telemetry catalog.

## Layout
```
agent/   Pi agent  (Python pkg, mock serial, MQTT, FastAPI debug API, tests, systemd)
cloud/   Hub       (docker-compose: Mosquitto TLS, TimescaleDB, Grafana, FastAPI backend)
slack/   Slack app (Bolt, Socket Mode)
catalog/ verbs.yaml (allowlist) + quantar_catalog.yaml (full catalog)
docs/    design docs
```

## Quick start (dev, no radio)
```bash
# Pi agent against the mock radio
cd agent && python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]' && pytest && quantar-agent --config config.example.yaml --mock

# Hub
cd ../cloud && ./mosquitto/certs/gen-certs.sh && docker compose up -d
```

See each subdirectory's README for details.

## License & disclaimer

MIT — see [`LICENSE`](LICENSE).

This software commands **RF transmitters**. Operate only equipment you are
licensed and authorized to control, in conformance with your radio license and
local regulations. The verb allowlist, role/confirm gates, and audit trail are
safety features — do not bypass them. No Motorola firmware, WinRSS, or
decompiled source is included in this repository; only the protocol facts needed
to interoperate with a station you own (see [`SPEC.md`](SPEC.md)).

