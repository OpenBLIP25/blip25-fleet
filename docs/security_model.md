# Security model — verb allowlist, authorization & audit

The fleet controls **RF transmitters**. A wrong or malicious command can take a
public-safety repeater off the air or cause an out-of-spec transmission. The
safety model is therefore defense-in-depth with a single hard invariant:

> **A Quantar will only ever execute a command produced by a named verb in
> `catalog/verbs.yaml`. There is no raw command passthrough, anywhere, ever.**

## Trust boundaries

```
 Slack user ──(1)──▶ Slack app ──(2)──▶ Backend API ──(3)──▶ MQTT ──(4)──▶ Pi agent ──(5)──▶ Quantar
            identity        signed req      authz+audit     mTLS+ACL    allowlist     serial
```

Each arrow is an independent check; a failure at any one stops the command.

1. **Slack → app.** Slack request signing (`X-Slack-Signature`, HMAC over raw
   body with the signing secret, ±5 min timestamp window) OR Socket Mode (no
   public endpoint). The Slack `user_id` is the actor identity. Channel/workspace
   allowlist.
2. **App → backend.** mTLS or a service token; the app forwards the verified
   Slack `user_id`, never trusts client-supplied roles.
3. **Backend authz.** The backend is the *only* component that turns an
   authenticated actor + verb + site into an authorized `cmd`. It performs, in
   order, and aborts on the first failure (each failure is audited):
   1. **Actor → role** lookup (`viewer/operator/admin`) from the authz store.
   2. **Role gate**: `role.rank >= verb.min_role.rank`.
   3. **Site scope**: actor must be permitted for `<site>` (per-actor site list).
   4. **Arg validation** against the verb's `args` schema (type/range/enum).
   5. **Rate limit**: per (actor) and per (actor, verb) token buckets; plus a
      global per-site reset-causing cooldown.
   6. **Danger gate**: `confirm` / `double-confirm` must be satisfied (below).
   7. **Audit (pre)**: write an `AUTHORIZED`/`DENIED` record *before* publish.
   8. Publish `cmd` with fresh `id` + `nonce`, `verbs_version`.
4. **MQTT.** Per-device client certificates (mTLS); a Mosquitto ACL pins each
   site's Pi to its own `quantar/<site>/#` subtree, and pins the backend to the
   command-publish role. A compromised Pi cert cannot publish another site's
   commands or read another site's traffic.
5. **Pi agent.** Re-validates as defense-in-depth (it does **not** trust that the
   backend got it right): verb ∈ allowlist; args re-validated; `verbs_version`
   matches; `ts` within `cmd_ttl_s`; `nonce` not replayed (LRU). Only then does
   it format the *template from verbs.yaml* (never the wire payload) and enqueue
   it behind the serial lock.

## Danger gates (human confirmation)

* `none` — execute immediately (read-only verbs).
* `confirm` — Slack renders a confirm button; the API requires `confirm=true`.
  Single step, no token (these are the *non-resetting* rf-affecting soft
  controls: `repeater_on/off`, `set_power`).
* `double-confirm` — for `station_disable` and `reset` (off-air). Two steps:
  1. Initial request returns a **server-issued, single-use token** bound to
     `(actor, site, verb, args)` with a short TTL (`dangerous_token_ttl_s`).
  2. The user must re-submit with that exact token. The token is consumed
     (one-shot) on use. This defeats fat-finger and stale-button replays and
     ensures the confirmer is the same authorized actor on the same target.

## Audit log (append-only)

Every authorization *decision* (allow or deny) and every `cmd/result` is written
to an **append-only** audit table in TimescaleDB. The pre-publish record and the
result are stitched by `cmd.id`. Records are never updated or deleted by the app
(DB grant: INSERT + SELECT only for the app role; no UPDATE/DELETE). Each record:

```
id, ts, cmd_id, actor, actor_role, origin, site, verb, args_json,
decision (authorized|denied|...), deny_reason, confirm_level, token_id,
result_status, result_detail, latency_ms, verbs_version, source_ip
```

The audit write **must succeed before** a state-changing `cmd` is published; if
the audit insert fails, the command is refused (`error`, fail-closed).

## Fail-closed defaults

* Unknown actor → `viewer`? **No** — unknown actor → *denied* (no implicit role).
* Unknown verb / version mismatch → denied at both backend and agent.
* Backend cannot reach the audit DB → state-changing commands refused.
* Agent in `RESETTING` → new commands get `busy` (not queued indefinitely).
* MQTT disconnected → agent buffers nothing for inbound `cmd` (commands are not
  retained); on reconnect it republishes birth + current telemetry.
* Rate-limit bucket empty → `denied` with `rate_limited`.

## What is intentionally NOT exposed

Alignment (`AL *`), codeplug/firmware (`RD/WR CP`, `SWDL`, `NEW CP`, `MOVE`),
reference/deviation calibration, and arbitrary `SET FREQ`/IP/addr changes are
**not** verbs. They are field/bench operations done interactively over the serial
console, never via the fleet. Adding any of them is a deliberate, reviewed change
to `verbs.yaml` — and even then `SWDL`/codeplug should remain out of band.
