# quantar-agent — the Pi agent

Deliverable 1 of the Quantar fleet. This process runs on the Raspberry Pi at a
site and is the **sole owner of the Quantar serial port** and the **sole
enforcement point of the verb allowlist** on the device side (defense in depth —
the backend enforces it first; the agent never trusts that it did).

It talks the reverse-engineered ASCII service protocol over serial, phones home
over MQTT/TLS, and exposes a localhost-only debug API. The radio is a
**safety-critical RF transmitter**; the deferred-reset recovery and the allowlist
are the safety core and are the most heavily tested code here.

See the shared contract in [`../SPEC.md`](../SPEC.md) and the allowlist in
[`../catalog/verbs.yaml`](../catalog/verbs.yaml). **Those files are
authoritative**; this package conforms to them.

## What it does

* **Serial** (`serial_backend.py`, `protocol.py`): 9600 8N1, CR-terminated,
  latin-1. Prompt state machine (`goto_root` → `PCTL -ECHO OFF` → `DORSS`).
  Decoders lifted from `tools/quantar.py`: STATION_STATUS char[17] = enabled,
  char[18] bit 0x1 = repeater; plus RSSI / ALARM RD / PA.
* **Allowlist** (`catalog.py`): loads `verbs.yaml`, validates args
  (type/range/enum, `transform: upper`), and renders the **exact** command
  string from the verb template. There is no raw passthrough.
* **Command queue** (`command_queue.py`): a single async consumer behind a serial
  lock. State machine `IDLE → BUSY → IDLE` / `IDLE → RESETTING → IDLE`. Rejects
  stale `ts` / replayed `nonce` / `verbs_version` mismatch (`rejected`), unknown
  or invalid verbs (`denied`), and returns `busy` while RESETTING.
* **Deferred-reset recovery** (`protocol.reset_recovery`, `executor.py`): SPEC §5
  — send, suppress the offline alert, sleep `deferred_reset_s`, poll for a
  *stable* prompt (must answer twice ≥ `reset_stable_gap_s` apart), re-enter RSS,
  verify STATION_STATUS, publish `reset_begin`/`reset_complete`, then return `ok`.
* **MQTT** (`mqtt_client.py`): paho v2, mTLS, retained LWT/birth on `status`, and
  publish helpers that bake in the SPEC §2 QoS/retain per topic. Injectable
  transport (`NullTransport`) so everything runs without a broker.
* **Telemetry** (`telemetry.py`): periodic read-only poll → `telemetry`, with
  `in_use` and alarm edge → `event`. Power/temp come from RAP metering, which is
  stubbed (`parse_rap_metering`) pending bench verification — emits `null`, never
  crashes.
* **Debug API** (`api.py`): `GET /healthz`, `/status`, `/verbs`, `POST /cmd`,
  bound to `127.0.0.1` only. **Opt-in and disabled by default** (`api.enabled:
  false` / `QUANTAR_API_ENABLED=1`). Because it is unauthenticated, `POST /cmd`
  permits **read-only verbs only** (`status`/`rssi`/`alarms`); any unknown or
  rf-affecting/reset-causing verb is rejected `403` before it reaches the queue.
  State-changing commands must come through the authorized MQTT path.

## Run it (no hardware needed)

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'

# Mock mode: in-memory fake Quantar + NullTransport MQTT, no broker, no serial.
# The debug API is OPT-IN; enable it for local poking:
QUANTAR_API_ENABLED=1 quantar-agent --mock
# debug API (read-only verbs only):
curl localhost:8088/healthz
curl localhost:8088/status
curl localhost:8088/verbs
curl -XPOST localhost:8088/cmd -H 'content-type: application/json' \
     -d '{"verb":"status"}'
# a state-changing verb is rejected 403 (use the authorized MQTT path instead):
curl -XPOST localhost:8088/cmd -H 'content-type: application/json' \
     -d '{"verb":"repeater_off"}'   # -> 403 "debug API permits read-only verbs only"
```

Real deployment uses `--config /etc/quantar-agent/config.yaml`; see
`config.example.yaml` and `systemd/quantar-agent.service`.

## Tests

```bash
pip install -e '.[dev]'
pytest -q          # all offline, no hardware, no broker
ruff check .
```

The suite covers the safety paths specifically:
`tests/test_catalog.py` (allowlist denies/validates/renders),
`tests/test_command_queue.py` (serialization, busy-during-reset, ttl/nonce/version
rejects), `tests/test_protocol.py` (prompt state machine + decoders vs the mock),
and `tests/test_reset_recovery.py` (the full deferred-reset recovery for
`station_disable` and `reset`: it waits, polls for stability, re-enters RSS,
verifies status, returns `ok`).

## Configuration

YAML file + `QUANTAR_*` env overrides (`config.py`). Key knobs: `site`,
`serial_port`, `poll_interval_s`, `cmd_ttl_s`, the `reset_*` recovery timings,
and the `mqtt`/`api` sections. `mock: true` (or `--mock`) swaps in the fake
backend and NullTransport.

## Safety invariants (do not regress)

1. The agent only ever sends a string rendered from a `verbs.yaml` template.
2. `station_disable` and `reset` always run the full reset-recovery sequence and
   suppress the offline alert for `deferred_reset_s + reset_grace_s`.
3. While RESETTING, every other command returns `busy` (never queued behind it).
4. Stale/replayed/version-mismatched commands are rejected before any serial I/O.
5. Nothing opens a serial port or a socket at import time.
