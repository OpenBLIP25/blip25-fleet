# Quantar Fleet — cloud hub (Proxmox)

The hub stack: **Mosquitto** (mTLS MQTT), **TimescaleDB** (history + audit),
the **backend** (FastAPI: ingest → Timescale, rules → alerts, authz + audit),
and **Grafana** (dashboards + a safety-net alerting net). Site Raspberry Pis
dial **in** to the broker over mutual TLS; Home Assistant bridges only the
`alert`/`status` topics out to a home broker.

```
 site Pi (agent) ──mTLS:8883──▶ Mosquitto ──▶ backend ──▶ TimescaleDB ◀── Grafana
                                   └──▶ (HA bridge pulls quantar/+/alert,status)
```

Contracts: topics/payloads in [`../SPEC.md`](../SPEC.md) §2–3, ACL + HA bridge
in [`../docs/mqtt_topics.md`](../docs/mqtt_topics.md), authz/audit in
[`../docs/security_model.md`](../docs/security_model.md), the verb allowlist in
[`../catalog/verbs.yaml`](../catalog/verbs.yaml).

## Prerequisites

* A Proxmox VM/LXC (or any host) with Docker Engine + the Compose plugin.
* `openssl` and `bash` on the host (for the cert generator).
* DNS or `/etc/hosts` so site Pis can resolve `HUB_HOSTNAME` to this host.
* Inbound `8883/tcp` (MQTT mTLS) reachable from the sites; `3000/tcp`
  (Grafana) reachable from your management network. Postgres is **not**
  exposed (bound to loopback only).

## 1. Configure

```bash
cp .env.example .env
$EDITOR .env        # set strong POSTGRES_PASSWORD, APP_DB_PASSWORD,
                    # GRAFANA_* and GRAFANA_DB_PASSWORD, set HUB_HOSTNAME
```

`.env` holds all secrets and is never committed. Required vars are enforced by
compose (`${VAR:?...}`) so a missing password fails fast.

## 2. Generate the PKI (mTLS)

```bash
HUB_HOSTNAME=hub.example.net ./mosquitto/certs/gen-certs.sh oviedo apopka
```

This creates the CA, the broker server cert (SAN = `HUB_HOSTNAME`), and client
certs for `quantar-backend`, `quantar-ha-bridge`, and each named site agent
(`quantar-agent-<site>`). It also syncs the Mosquitto ACL's managed agent block
so each agent CN maps to `quantar/<site>/#`. Re-run later with more sites to
**add** them (idempotent). See [`mosquitto/certs/README.md`](mosquitto/certs/README.md).

> The cert CN is the MQTT username (`use_identity_as_username true`), and the
> ACL ([`mosquitto/acl/acl.conf`](mosquitto/acl/acl.conf)) pins each identity
> to exactly its topics. A compromised site cert can neither command nor read
> another site.

## 3. Bring it up

```bash
docker compose up -d
docker compose ps          # all services should become healthy
docker compose logs -f backend
```

`init.sql` runs once on first DB init: it creates the `telemetry`/`events`
hypertables, the `alerts` latch table, the **append-only** `audit` hypertable,
retention/compression policies, and two least-privilege roles —
`APP_DB_USER` (backend; **INSERT+SELECT only** on `audit`) and `GRAFANA_DB_USER`
(read-only). The backend connects as `APP_DB_USER`, never the superuser.

> Changing the schema after first init requires a migration (or wiping the
> `timescale_data` volume in dev). `init.sql` only runs on an empty data dir.

## 4. Verify

```bash
# Broker auth smoke test (from the host, using the backend identity):
docker run --rm --network quantar-fleet_fleet \
  -v "$PWD/mosquitto/certs:/c:ro" eclipse-mosquitto:2 \
  mosquitto_pub -h mosquitto -p 8883 --cafile /c/ca.crt \
  --cert /c/quantar-backend.crt --key /c/quantar-backend.key \
  -t quantar/_health/cmd -m ping -q 1

# Grafana:  http://<hub>:3000  (login GRAFANA_ADMIN_USER / _PASSWORD)
#   Dashboard: Quantar / "Quantar Fleet — Overview"
```

## 5. Distribute site + HA credentials

* Each Pi gets `ca.crt` + its own `quantar-agent-<site>.{crt,key}` (secure copy).
* The HA home broker gets `ca.crt` + `quantar-ha-bridge.{crt,key}`; configure
  the one-way bridge per [`../docs/mqtt_topics.md`](../docs/mqtt_topics.md)
  (Option A). `ca.key` never leaves the hub.

## Ports

| Port | Service | Exposure |
|------|---------|----------|
| `8883/tcp` | Mosquitto (MQTT mTLS) | LAN/site-facing — the only MQTT port |
| `3000/tcp` | Grafana | management network |
| `${BACKEND_HOST_PORT:-8000}/tcp` | backend HTTP API | management network / Slack app |
| `5432/tcp` | TimescaleDB | **loopback only** (`127.0.0.1`) |

## Services & files

| Path | Purpose |
|------|---------|
| `docker-compose.yml` | the stack (mosquitto, timescaledb, backend, grafana; slack commented) |
| `.env.example` | env template (copy to `.env`) |
| `mosquitto/config/mosquitto.conf` | mTLS listener on :8883, anonymous off, CN-as-username |
| `mosquitto/acl/acl.conf` | per-identity topic ACL (managed agent block) |
| `mosquitto/certs/gen-certs.sh` | CA + server + client cert generator (idempotent) |
| `timescaledb/init.sql` | schema + hypertables + append-only audit + least-priv roles |
| `grafana/provisioning/datasources/` | Timescale (Postgres) read-only datasource |
| `grafana/provisioning/dashboards/` | fleet overview dashboard |
| `grafana/provisioning/alerting/` | safety-net alert rules + contact point + policy |
| `backend/` | FastAPI app (owned by the backend component; built here) |

## Operations notes

* **Backups:** snapshot the `timescale_data` volume (or `pg_dump`) — it holds
  the **audit trail of record**. The `mosquitto_data` volume holds retained
  `status`/`alert` latches; losing it just means latches repopulate on next
  publish. Certs in `mosquitto/certs` are regenerable but back up `ca.key`
  offline if you want to add sites without reissuing the CA.
* **Alerting:** the canonical alert path is backend rules → retained MQTT
  `alert` → Slack + HA. Grafana's provisioned rules are a secondary,
  operator-facing net over stored telemetry; point its contact point at a real
  webhook/Slack if you want Grafana to notify directly.
* **Upgrades:** `docker compose pull && docker compose up -d`. Pin image tags
  before production if you need reproducible rebuilds.
