# Quantar Fleet — cloud backend (deliverable 3, "the brains")

A FastAPI service that ingests the MQTT firehose into TimescaleDB, runs a rules
engine that publishes the canonical retained alerts, and owns the **only**
authorized command path to the stations (authz + append-only audit + commander),
plus Slack slash-command handling.

It is the single authorized publisher of `quantar/<site>/cmd` (SPEC §1). Humans
never publish `cmd` directly. Everything here is defense-in-depth and
**fail-closed** (see `../../docs/security_model.md`).

## Layout

```
app/
  config.py         pydantic-settings (env + optional yaml); no side effects at import
  models.py         pydantic v2 mirrors of SPEC §3 wire models + DB rows + API models
  catalog.py        loads ../../catalog/verbs.yaml -> typed Catalog (authz source of truth)
  actors.py         loads the authz store (actor -> role + sites); NO implicit role
  authz.py          the authorization core: authorize(actor,site,verb,args,confirm,token)->Decision
  audit.py          append-only audit writes; audit-before-publish; fail-closed
  db.py             asyncpg pool; idempotent ingest; append-only two-row audit; SCHEMA_SQL
  commander.py      Decision -> publish cmd -> await correlated cmd/result -> stitch audit
  rules.py          threshold rules engine; PRIMARY alert publisher with hysteresis latches
  mqtt.py           paho v2 TLS client; subscribe + dispatch + publish; CommandTransport
  slack_handler.py  Slack HMAC verify + slash parsing + the shared SlackCommandService API
  main.py           FastAPI app + lifespan wiring + HTTP routes
config/
  actors.example.yaml      seed authz store (copy to actors.yaml)
  thresholds.example.yaml  seed alert thresholds (or set QF_THRESH_* env)
tests/                pytest suite (offline; mock DB + transport)
Dockerfile  pyproject.toml
```

## Authorization pipeline (`authz.py`)

`authorize()` runs the steps from `security_model.md` §3 **in order, aborting on
the first failure**; every failure is auditable:

1. **verb in allowlist** (else `unknown_verb`)
2. **actor -> role** (unknown actor => `unknown_actor`; there is **no implicit role**)
3. **role gate** — `role.rank >= verb.min_role.rank` (else `role_denied`)
4. **site scope** — actor's site list must include the site (or `*`) (else `site_scope`)
5. **arg validation** — type/range/enum from `verbs.yaml`; unknown args rejected; enum
   transforms applied (e.g. `on` -> `ON`) (else `bad_args`)
6. **rate limit** — per-actor + per-(actor,verb) token buckets, plus a per-site
   reset-causing cooldown. Buckets are **checked** here but **consumed only on a
   terminal ALLOW** so that a confirm/token-issue step never burns budget
   (critical: reset verbs are `rate_limit_per_min: 1`).
7. **danger gate**:
   * `none` — allow immediately.
   * `confirm` — requires `confirm=true`; otherwise returns `needs_confirm`.
   * `double-confirm` — first call issues a **server-side, single-use token**
     bound to `(actor, site, verb, args)` with TTL `dangerous_token_ttl_s`; the
     caller must resubmit with that token, which is consumed on use. A binding
     mismatch (`token_mismatch`) does **not** burn the token (no fat-finger
     penalty); an expired token is purged (`token_expired`).

The engine is pure w.r.t. I/O: clock and the bucket/cooldown/token stores are
injected, so the whole pipeline is deterministically unit-tested.

## Audit (`audit.py` + `db.py`) — append-only, no UPDATE

Per `security_model.md`, the audit table is granted **INSERT + SELECT only** for
the app role. To honor "never UPDATE/DELETE" we model the trail as **two append
rows keyed by `cmd_id`**:

* `insert_audit_pre` appends the **decision** row (authorized/denied/error,
  `result_status` NULL) and returns its id. This is the durable record that
  **must exist before** a state-changing `cmd` is published.
* `insert_audit_result` appends a **separate** result row (`result_status` set,
  `decision` NULL) keyed by the same `cmd_id`.

Reading an audit trail folds the rows for a `cmd_id` together (`GET /audit`).
This makes tampering by the app role impossible by construction. If the
pre-publish write fails, the commander returns `error` and **does not publish**
(fail-closed).

## Commander (`commander.py`)

For an allowed `Decision`: mint fresh `id`+`nonce`, stamp `verbs_version`, write
the decision audit row (refuse on failure), `register_waiter`, publish
`quantar/<site>/cmd` (QoS1, no-retain), await the correlated `cmd/result` up to
`cmd_result_timeout_s` (timeout => synthetic `timeout` result), then append the
result audit row. The MQTT transport is an injected protocol so this is fully
testable offline.

## Rules engine (`rules.py`)

The backend is the **primary** alert publisher (SPEC §3.3). Per `(site, kind)`
it maintains a retained-alert latch with hysteresis (separate trip/clear bounds)
to stop flapping. Kinds: `over_temp`, `under_voltage`, `alarm_active`,
`station_disabled` (telemetry-driven) and `offline` (backend-only, driven by the
retained `status` LWT). On each edge it publishes the retained
`quantar/<site>/alert`, stores it, and notifies Slack. Thresholds are
configurable via `config/thresholds.yaml` or `QF_THRESH_*` env.

## HTTP API (`main.py`)

| Method | Path | Notes |
|--------|------|-------|
| GET  | `/healthz` | liveness + db/mqtt/verbs_version |
| GET  | `/sites` | last-known status per site |
| GET  | `/sites/{site}/telemetry?limit=` | recent telemetry (flattened) |
| GET  | `/audit?site=&actor=&verb=&limit=` | filtered append-only audit trail |
| POST | `/command` | programmatic authorized command (Bearer service token) |
| POST | `/slack/command` | Slack slash webhook (HMAC verified) |

`POST /command` body: `{site, verb, args, actor?, reason, confirm, token}`. A
`double-confirm` first call returns `status:"pending_confirm"` with a
`confirm_token`; resubmit with `token` set. CORS is **off** by default.

**Trust model (the asserted identity is bound to the credential, not the body).**
The route authenticates the `Authorization: Bearer <token>` and resolves it to a
caller (`_authenticate_caller`):

* `QF_SLACK_RELAY_TOKEN` → the **trusted Slack relay**. It MAY assert
  `slack:<user>` actors via `body.actor` (the relay already verified the user); a
  non-`slack:` actor is rejected `400`. Protect this token as strongly as admin
  credentials.
* `QF_API_SERVICE_TOKEN` → the **generic programmatic** token. `body.actor` is
  **ignored**; the caller always acts as the fixed `QF_API_SERVICE_ACTOR`
  (default `api:service`, pinned to a least-privilege role in the actor store).
  It therefore cannot impersonate an admin.
* Wrong token → `401`. Neither token configured → `503` (fail-closed).

`origin` is always derived server-side from the credential (`slack` for the
relay, `api` for the generic token); any `origin` in the body is ignored.

Reset-causing verbs use a longer per-verb await window (≈ `deferred_reset_s*3+30`)
so the backend waits out the agent's deferred-reset recovery; non-reset verbs use
`QF_CMD_RESULT_TIMEOUT_S`.

The Slack route verifies `X-Slack-Signature` (HMAC-SHA256 over
`v0:{ts}:{body}`, ±`slack_timestamp_window_s`, constant-time) before doing
anything. The transport-agnostic `SlackCommandService` is also importable by the
Socket-Mode Bolt app in `../../slack/` so both front-ends share one authz/audit
path.

## Configuration (env, `QF_` prefix)

| Var | Default | Purpose |
|-----|---------|---------|
| `QF_DB_DSN` | `postgresql://quantar:quantar@localhost:5432/quantar` | asyncpg DSN |
| `QF_MQTT_HOST` / `QF_MQTT_PORT` | `localhost` / `8883` | broker |
| `QF_MQTT_TLS_ENABLE` | `true` | mTLS (set CA/cert/key vars) |
| `QF_MQTT_CA_CERT` / `QF_MQTT_CLIENT_CERT` / `QF_MQTT_CLIENT_KEY` | – | TLS material |
| `QF_VERBS_PATH` | `../../catalog/verbs.yaml` | the safety contract |
| `QF_ACTORS_PATH` | `config/actors.example.yaml` | authz store |
| `QF_THRESHOLDS_PATH` | `config/thresholds.example.yaml` | alert thresholds |
| `QF_CMD_RESULT_TIMEOUT_S` | `15` | command await budget |
| `QF_RESET_COOLDOWN_S` | `300` | per-site reset-causing cooldown |
| `QF_SLACK_SIGNING_SECRET` | – | Slack request signing (required for /slack) |
| `QF_API_SERVICE_TOKEN` | – | Generic Bearer token for `POST /command`; acts only as `QF_API_SERVICE_ACTOR` (body.actor ignored) |
| `QF_API_SERVICE_ACTOR` | `api:service` | Fixed actor the generic token acts as (pin to a least-privilege role) |
| `QF_SLACK_RELAY_TOKEN` | – | Trusted Slack-relay Bearer token; MAY assert `slack:<user>` actors. Protect as admin. |
| `QF_CORS_ENABLE` | `false` | leave off |

At least one of `QF_API_SERVICE_TOKEN` / `QF_SLACK_RELAY_TOKEN` must be set or
`POST /command` is disabled (`503`, fail-closed).

Secrets are env-only and never committed.

## Run

```bash
# dev (no TLS, local Timescale + Mosquitto):
pip install -e '.[dev]'
export QF_MQTT_TLS_ENABLE=false QF_API_SERVICE_TOKEN=dev-token
export QF_SLACK_SIGNING_SECRET=dev-secret
uvicorn app.main:app --reload

# apply the schema once (psql):
python -c "from app.db import SCHEMA_SQL; print(SCHEMA_SQL)" | psql "$QF_DB_DSN"

# container:
docker build -t quantar-backend .
# (docker-compose in ../ mounts ../../catalog -> /catalog and wires Timescale + Mosquitto)
```

The FastAPI `app` object is import-safe: `build_app()` constructs the app but
opens **nothing**. The DB pool and the MQTT loop start only in the lifespan when
uvicorn actually runs.

## Tests

```bash
pytest -q        # 60 tests, fully offline (mock DB + transport, injected clock)
ruff check app tests
```

Coverage of the scrutinized path includes: unknown-actor denial; operator
cannot reset (role gate); viewer cannot `repeater_off`; site-scope enforcement;
arg range/enum/unknown-arg rejection; per-verb and per-actor rate-limit trips +
refill; double-confirm token required / single-use / bound to exact
actor+site+verb+args / expiry / fat-finger preservation; reset cooldown;
**audit-write-failure => command refused (fail-closed)**; commander timeout and
publish-failure paths; Slack signature verify + slash parsing + confirm flows;
rules-engine hysteresis latches.
