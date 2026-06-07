# Architecture

## Goals
* Manage a fleet of deployed Motorola Quantar repeaters as IoT devices.
* Drop the Tailscale-for-everything dependency: each site phones home **outbound
  only** over MQTT/TLS, solving NAT/CGNAT.
* A web dashboard (Grafana) for status/admin; Slack for alerts + a few commands.
* A separate Home Assistant instance gets *critical alerts only*, additively.
* Treat the radio as a safety-critical RF transmitter: no raw command path.

## Data flow

1. **Pi agent** owns the serial link, polls the Quantar on a schedule via the
   verb allowlist, and publishes `telemetry` (+ `event`/`alert` on edges).
2. **Mosquitto** (TLS, per-device certs, ACL) is the only ingress; everything is
   outbound from the Pi.
3. **Backend** subscribes to all sites, writes telemetry to **TimescaleDB**, runs
   the **rules engine** (thresholds → `alert` + Slack), serves the **authz/audit**
   command path, and handles **Slack** slash commands.
4. **Grafana** reads TimescaleDB for dashboards + its own alerting.
5. **Slack Bolt** app (Socket Mode) pushes alerts and accepts authorized commands.
6. **Home Assistant** bridges `quantar/+/alert` from the cloud broker.

## Why this split
* **Custom backend + Timescale + Grafana** instead of hand-rolled dashboards/TSDB
  or an all-in-one: Grafana gives panels+alerting for free; Timescale gives
  efficient time-series + plain SQL for the audit log; the FastAPI backend is
  where the *safety logic* (authz, audit, rules, deferred-reset awareness) lives.
* **HA is secondary/additive**: enabled purely by the MQTT-transport choice, it
  needs zero radio-side changes and stays on its own broker (see
  `mqtt_topics.md`).
* **Single serial owner**: the Pi agent serializes all radio access behind one
  in-process lock + queue. Hardware has no parallelism; the rest of the stack is
  fully concurrent.

## Component map → deliverables
| Dir | Deliverable | Tech |
|-----|-------------|------|
| `agent/` | 1 — Pi agent | Python, pyserial, asyncio-mqtt/paho, FastAPI (debug), pytest |
| `docs/mqtt_topics.md` | 2 — MQTT design + HA bridge | — |
| `cloud/` | 3 — Cloud hub | docker-compose, Mosquitto, TimescaleDB, Grafana, FastAPI |
| `slack/` | 4 — Slack app | Slack Bolt (Socket Mode) |
| `CATALOG.md`, `catalog/` | 5 — Command catalog | generated from decompile |

## Deployment
* **Pi**: `agent/` installed as a venv + `systemd` unit (`agent/systemd/`),
  config in `/etc/quantar-agent/config.yaml`, client cert provisioned per site.
* **Hub (Proxmox LXC/VM)**: `cd cloud && docker compose up -d`. Certs generated
  by `cloud/mosquitto/certs/gen-certs.sh` (CA + server + one client cert per
  site + backend + ha-bridge).
* **Slack**: run `slack/` as its own container/service or alongside the backend.
