# Quantar Fleet — Slack app (deliverable 4)

A [Slack Bolt](https://slack.dev/bolt-python/) app running in **Socket Mode**:
outbound-only, no public endpoint, no inbound webhook to secure. It is a *thin
presentation + forwarding* layer over the cloud backend.

> **Safety lives in the backend.** This app never opens MQTT, never decides
> authorization, never re-implements the verb allowlist for control. It resolves
> the Slack user as the *actor*, forwards commands to the backend over HTTP, and
> renders the backend's allow / deny / confirm / result back into Slack. The
> backend is the single authz + audit + MQTT-publish point (see
> [`../docs/security_model.md`](../docs/security_model.md), [`../SPEC.md`](../SPEC.md)).

## Commands

| Slash command            | Verb(s)                     | Class         | Confirm flow      |
|--------------------------|-----------------------------|---------------|-------------------|
| `/status <site>`         | `status`                    | read-only     | none              |
| `/rssi <site> [s] [d]`   | `rssi`                      | read-only     | none              |
| `/alarms <site>`         | `alarms`                    | read-only     | none              |
| `/rptr <site> on\|off`   | `repeater_on`/`repeater_off`| rf-affecting  | single confirm    |
| `/power <site> <watts>`  | `set_power`                 | rf-affecting  | single confirm    |
| `/disable <site> on\|off`| `station_disable`           | reset-causing | **double confirm**|
| `/reset <site>`          | `reset`                     | reset-causing | **double confirm**|

Verb metadata (danger level, arg ranges, min role) is read from the shared
[`../catalog/verbs.yaml`](../catalog/verbs.yaml) — the single source of truth —
for *presentation only* (confirm dialogs, client-side arg hints). The backend
re-validates everything authoritatively.

### Confirm handshake (driven by the backend)

* **Single confirm** (`repeater_*`, `set_power`): the first submission goes to the
  backend with `confirm=false`. If the backend returns `status="confirm_required"`
  (no token), the app renders a Confirm button. Clicking it re-submits the same
  `(site, verb, args)` with `confirm=true`.
* **Double confirm** (`station_disable`, `reset`): the first submission returns
  `status="confirm_required"` **with a one-shot `token`** (bound by the backend to
  `actor+site+verb+args`, TTL `dangerous_token_ttl_s`). The danger button carries
  that exact token; clicking it re-submits with `confirm=true` + `token`. The
  backend consumes the token on use — this defeats fat-finger and stale-button
  replays and ensures the confirmer is the same authorized actor on the same
  target (see security model §"Danger gates").

The app does **not** mint or validate tokens itself; it only relays the token the
backend issued. State for the confirm flow is carried entirely in the Slack button
`value` payload, so the app stays stateless across restarts.

## Backend HTTP contract

```
POST {backend}/command
  Authorization: Bearer <service_token>
  body: {actor, site, verb, args, confirm, token?}
  ->   {status, detail, token?, expires_at?, result?, latency_ms?}
```

`status` ∈ `ok | denied | error | timeout | busy | rejected | confirm_required`
(the SPEC §3.5 set plus `confirm_required` for the danger handshake). `actor` is
always `slack:<user_id>`; the app never sends a role. See
[`quantar_slack/backend.py`](quantar_slack/backend.py).

## Alerts

The **backend rules engine is the single writer** of the retained
`quantar/<site>/alert` latches (SPEC §3.3) and the single MQTT subscriber. To
**avoid duplicate alerting** and a second cert/ACL principal, this app does **not**
subscribe to MQTT. Instead [`quantar_slack/alerts.py`](quantar_slack/alerts.py)
exposes formatting + dispatch helpers the backend imports/uses:

* `render_alert(alert) -> blocks` — pure Block Kit renderer for a §3.3 alert (and
  the derived `in_use` notice). Usable even when the backend posts via an incoming
  webhook (no bot token needed).
* `AlertDispatcher(web_client, alert_channel).post_alert(alert)` — posts a rendered
  alert to the configured alert channel via the bot token.

The backend owns the trip/clear **edge** logic (idle→active in-use, temp/voltage/
alarm thresholds, offline/LWT); this app just renders whatever `active` it is told,
so it never double-fires. If you prefer the backend to post directly via its own
Slack webhook, import `render_alert` there and skip `AlertDispatcher`.

Mapping of requested alert sources → §3.3 `kind`:

| Source                          | `kind`                                  |
|---------------------------------|-----------------------------------------|
| idle→active "repeater in use"   | `in_use` (derived; `active` true/false) |
| temperature threshold           | `over_temp`                             |
| voltage threshold               | `under_voltage`                         |
| internal alarm threshold        | `alarm_active`                          |
| offline (LWT)                   | `offline` (backend-only per SPEC §3.3)  |
| station disabled                | `station_disabled`                      |

## Configuration

All via env (prefix `QUANTAR_SLACK_`) — see
[`quantar_slack/config.py`](quantar_slack/config.py). Secrets via env only.

| Env var                                  | Meaning                                            |
|------------------------------------------|----------------------------------------------------|
| `SLACK_BOT_TOKEN`                        | `xoxb-…` bot token (`commands`, `chat:write`)      |
| `SLACK_APP_TOKEN`                        | `xapp-…` app-level token (`connections:write`)     |
| `QUANTAR_SLACK_BACKEND_BASE_URL`         | Backend base URL (default `http://127.0.0.1:8000`) |
| `QUANTAR_SLACK_BACKEND_SERVICE_TOKEN`    | Bearer token the app uses to call the backend      |
| `QUANTAR_SLACK_CHANNEL_ALLOWLIST`        | Comma-separated channel IDs allowed to command     |
| `QUANTAR_SLACK_ALERT_CHANNEL`            | Channel ID where alerts are posted                 |
| `QUANTAR_SLACK_USER_RATE_LIMIT_PER_MIN`  | Client-side per-user hint (default 20)             |
| `QUANTAR_SLACK_VERBS_YAML_PATH`          | Path to `verbs.yaml` (default `../catalog/verbs.yaml`) |

> An empty channel allowlist **denies all** commands (fail-closed). The allowlist
> is enforced both on the slash command and on the confirm button action; the
> backend re-checks regardless.

## Run

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"

export SLACK_BOT_TOKEN=xoxb-…
export SLACK_APP_TOKEN=xapp-…
export QUANTAR_SLACK_BACKEND_SERVICE_TOKEN=…
export QUANTAR_SLACK_BACKEND_BASE_URL=http://hub.example.net:8000
export QUANTAR_SLACK_CHANNEL_ALLOWLIST=C0123ABC,C0456DEF
export QUANTAR_SLACK_ALERT_CHANNEL=C0123ABC

quantar-slack          # starts the Socket Mode handler
```

## Tests

```bash
pytest          # offline; backend HTTP is mocked via httpx.MockTransport
ruff check .
```

Covered: command parsing/validation, single-vs-double confirm token handling,
channel-allowlist + rate-limit gating, backend deny/transport rendering, and alert
formatting/dispatch.

## Slack app setup

Create the app from [`manifest.example.yaml`](manifest.example.yaml) (App Manifest
→ paste). It enables Socket Mode, declares the slash commands, and requests scopes
`commands` + `chat:write`. Then generate an app-level token with `connections:write`
(→ `SLACK_APP_TOKEN`) and install to the workspace to get the bot token
(→ `SLACK_BOT_TOKEN`). Because we use Socket Mode, **no request URLs** are needed.
