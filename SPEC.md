# Quantar Fleet — Integration Contract (SPEC)

This is the **shared contract** for every component in the stack. The Pi agent,
the cloud backend, the Slack app, and Home Assistant all integrate through the
MQTT topics and JSON payloads defined here. **Do not diverge** — if a field
changes, it changes here first.

> The Quantar service protocol used here was derived from a reverse-engineering
> study of Motorola's WinRSS R14.13.00. **That decompile and any Motorola
> firmware/software are NOT included in this repository** — only the protocol
> facts (command syntax + safety classification) needed to talk to a station you
> own. The radio is treated as an opaque, *mockable* interface; no component in
> this repo opens a real serial port during development or test.

---

## 1. Components & ownership

```
 site (x N)                              Proxmox hub                      home / phone
 ┌───────────────────────┐  MQTT/TLS    ┌────────────────────────────┐
 │ Quantar  ── serial ──▶ │ ───────────▶│ Mosquitto (TLS, mTLS certs)│
 │ Raspberry Pi           │   :8883     │   │                        │
 │  quantar-agent (this)  │             │   ├─▶ backend (FastAPI)     │   Slack
 │   - SOLE serial owner  │◀─── cmd ────│   │    ingest→Timescale     │◀─▶ Bolt app
 │   - verb allowlist     │             │   │    rules→alerts         │    (Socket Mode)
 │   - MQTT + debug API   │             │   │    authz + audit        │
 └───────────────────────┘             │   ├─▶ TimescaleDB           │
                                        │   └─▶ Grafana               │
                                        └──────────┬─────────────────┘
                                          bridge (alert topic only)
                                                   ▼
                                        Home Assistant (own Mosquitto)
```

* **Pi agent** is the *only* writer of `telemetry/status/event/alert/cmd/result`
  for its own site, and the *only* reader of `cmd`. It is the single owner of the
  serial port and the single enforcement point of the verb allowlist.
* **Backend** is the only authorized publisher of `cmd` (after authz + audit).
  Humans never publish `cmd` directly.
* **Slack app** talks to the backend, never to MQTT directly for commands.
* **Home Assistant** subscribes to `alert` only, via a one-way broker bridge.

---

## 2. MQTT topic tree

`<site>` is a lowercase slug, `[a-z0-9-]+`, e.g. `oviedo`. One site == one Pi == one Quantar.

| Topic | Dir (agent POV) | QoS | Retain | Purpose |
|-------|-----------------|-----|--------|---------|
| `quantar/<site>/telemetry`  | pub | 0 | no  | Periodic health firehose (10–30 s). |
| `quantar/<site>/status`     | pub | 1 | **yes** | Birth/LWT online↔offline. Retained = instant offline on connect. |
| `quantar/<site>/event`      | pub | 1 | no  | Discrete edges (in-use start/stop, alarm set/clear, reset begin/done). |
| `quantar/<site>/alert`      | pub | 1 | **yes** | **Critical-only**, retained, the *single* topic HA bridges. |
| `quantar/<site>/cmd`        | **sub** | 1 | no | Inbound command request (backend → agent). |
| `quantar/<site>/cmd/result` | pub | 1 | no | Command outcome (agent → backend). |

Wildcards the backend subscribes to: `quantar/+/telemetry`, `quantar/+/status`,
`quantar/+/event`, `quantar/+/alert`, `quantar/+/cmd/result`.

### LWT / birth (the `status` topic)
* **LWT** (registered at CONNECT, retained): `{"site","state":"offline","ts"}`.
* **Birth** (published on successful connect, retained): `{"site","state":"online","ts","agent_version","verbs_version","fw_ver","station_name"}`.

---

## 3. Payload schemas (JSON, UTF-8)

All timestamps are RFC-3339 UTC (`2026-06-06T17:04:05Z`). All payloads carry
`site` and `ts`. Unknown/unavailable numeric fields are `null`, never omitted-as-0.
Canonical pydantic models live in `agent/quantar_agent/models.py` and are mirrored
in `cloud/backend/app/models.py` — they MUST stay byte-compatible.

### 3.1 `telemetry`
```json
{
  "site": "oviedo",
  "ts": "2026-06-06T17:04:05Z",
  "seq": 4123,
  "uptime_s": 86400,
  "station": {
    "enabled": true,           // STATION_STATUS char[17] in 89AB
    "repeater": true,          // STATION_STATUS char[18] bit 0x1
    "pa_on": true,             // GET PA ON
    "status_raw": "000401416fbf8b"
  },
  "rf": {
    "rssi_dbm": -120.7,        // GET DSP RSSI
    "ber": 0.0,
    "tx_freq_hz": 145110000,
    "rx_freq_hz": 144510000,
    "tx_power_w": 95.0,        // ext wattmeter / metering, null if absent
    "tx_power_pct": 100
  },
  "power": { "v28": 28.1, "v14": 13.8, "v5": 5.01, "batt_v": 13.6, "charger_v": 13.9 },
  "temp":  { "heatsink_c": 41.2, "battery_c": 25.0 },
  "alarms": { "active": ["RX_SYNTH_LOCK"], "count": 1, "raw": "..." },
  "in_use": false             // derived: rx busy / repeating right now
}
```

### 3.2 `event`
```json
{ "site":"oviedo", "ts":"...", "kind":"in_use_start", "detail": { } }
```
`kind` ∈ `in_use_start | in_use_stop | alarm_set | alarm_clear | reset_begin |
reset_complete | reconnect | config_change`.

### 3.3 `alert`  (retained, critical-only — the HA bridge topic)
**Primary publisher is the cloud backend rules engine** (single writer keeps the
retained latches consistent; `offline` alerts are backend-only since an offline
Pi cannot announce itself). The agent publishes `telemetry/status/event/cmd-result`;
it may additionally publish an `alert` for a locally-detected hazard (e.g. it
still has serial but lost the broker) but the backend owns the canonical set.
One retained message **per (kind)**; republished with `active:false` when it clears.
```json
{ "site":"oviedo", "ts":"...", "severity":"critical",
  "kind":"over_temp", "active":true, "value":78.5, "threshold":75.0,
  "message":"Heatsink 78.5°C exceeds 75°C" }
```
`kind` ∈ `offline | over_temp | under_voltage | alarm_active | station_disabled`.
`severity` ∈ `critical | warning`. (Only `critical` is bridged to HA by default.)

### 3.4 `cmd`  (backend → agent)
```json
{ "id":"<uuid4>", "ts":"...", "verb":"repeater_off", "args": {},
  "actor":"slack:U0123", "origin":"slack|api|rule", "reason":"manual",
  "verbs_version":3, "nonce":"<uuid4>" }
```
* `id` is the correlation id echoed back in `cmd/result`.
* The agent **rejects**: unknown `verb`; `verb` not in allowlist; `args` failing
  schema; `ts` older than `cmd_ttl_s`; a replayed `nonce` (LRU of recent nonces);
  `verbs_version` mismatch. Authz/role/rate are enforced by the **backend** before
  publish; the agent re-validates allowlist+args+schema as defense in depth.

### 3.5 `cmd/result`  (agent → backend)
```json
{ "id":"<uuid4>", "ts":"...", "site":"oviedo", "verb":"repeater_off",
  "status":"ok", "detail":"RPTR=OFF", "result": { "repeater": "OFF" },
  "latency_ms": 412 }
```
`status` ∈ `ok | denied | error | timeout | busy | rejected`.
`denied` = allowlist/schema reject at agent; `busy` = queue/lock contention or
station in reset-recovery; `rejected` = stale/replayed/version-mismatch.

---

## 4. Verb allowlist

Defined in **`catalog/verbs.yaml`** (machine-readable, loaded by agent + backend +
Slack). Eight verbs: `status, rssi, alarms` (read-only), `repeater_on,
repeater_off, set_power` (rf-affecting), `station_disable, reset` (reset-causing).
See `docs/security_model.md` for the full authz/audit model. The
`station_disable` and `reset` verbs MUST honor the deferred-reset recovery
sequence (§5).

---

## 5. Deferred-reset behavior (HARD REQUIREMENT)

`SET STATION_DISABLE ON|OFF` and `RESET` return their `RSS:` prompt, then the
station reboots **~5–12 s later** (RESET: up to ~40 s). Commands sent in that
window are silently swallowed. The agent's reset-recovery sequence:

1. Publish `event{kind:reset_begin}`; mark station state `RESETTING`.
2. Send the verb's command; capture the `RSS:` reply.
3. **Suppress the offline alert** for `deferred_reset_s + grace`.
4. Sleep `deferred_reset_s`.
5. Poll for a *stable* prompt: it must answer twice ~3 s apart (the station
   answers briefly, reboots, then comes back).
6. Re-enter RSS (`goto_root` → `PCTL -ECHO OFF` → `DORSS`).
7. `GET STATION_STATUS 4`, verify expected state; publish
   `event{kind:reset_complete}` and a fresh `telemetry`.
8. Return `cmd/result{status:ok}` only after the station is verified back.

While `RESETTING`, all other queued commands get `status:busy`.

---

## 6. Repo layout

```
fleet/
  SPEC.md                 <- this file (the contract)
  README.md
  CATALOG.md              <- deliverable 5: tagged command/telemetry catalog
  catalog/verbs.yaml      <- verb allowlist (loaded at runtime)
  catalog/quantar_catalog.yaml  <- full machine-readable command catalog
  docs/architecture.md
  docs/mqtt_topics.md     <- deliverable 2: topics + HA bridge config
  docs/security_model.md  <- verb allowlist + authz + audit threat model
  agent/                  <- deliverable 1: Pi agent (Python pkg + tests + systemd)
  cloud/                  <- deliverable 3: docker-compose, mosquitto, timescaledb,
                             grafana, backend (FastAPI)
  slack/                  <- deliverable 4: Bolt Socket-Mode app
```

---

## 7. Conventions every component follows

* Python 3.11+, `ruff`-clean, type-hinted, `pydantic v2` for all wire models.
* Config via env + a YAML file; secrets via env only (never committed).
* Structured logging (JSON) to stdout; one correlation `id` threaded end-to-end
  (`cmd.id`) so a Slack command can be traced agent→station→result→audit.
* Every state-changing action (any non-read-only verb) produces an **audit
  record** in the backend before the `cmd` is published, and the `cmd/result`
  is stitched back to it. See `docs/security_model.md`.
