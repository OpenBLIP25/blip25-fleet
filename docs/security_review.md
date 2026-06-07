# Adversarial security review — authz/audit/command-safety path

Multi-agent adversarial review (7 attack lenses → independent verification pass).
27 raw findings → **15 confirmed real** after verification. The core authz model
(role gate, site scope, unknown-actor deny, double-confirm token binding/single-use/
TTL, agent-side allowlist defense-in-depth, MQTT per-site ACL) was verified **sound**.
Confirmed issues and their remediation status:

| # | Sev | Finding | Status |
|---|-----|---------|--------|
| 1 | **critical** | `POST /command` trusted client-supplied `actor` → any service-token holder could impersonate an admin/any site (confused deputy). | **fixed** — service-token registry; only the Slack relay credential may assert actors, others pinned to a fixed non-privileged actor. |
| 2 | low | `POST /command` let caller set `origin` freely (audit pollution). | **fixed** — origin derived server-side from the caller credential. |
| 3 | high | Double-confirm token store unbounded (`purge_expired` dead code, mint unthrottled) → memory DoS. | **fixed** — global + per-actor caps, opportunistic purge, fail-closed on overflow. |
| 4 | high | Agent local debug API `POST /cmd` ran state-changing verbs with no authz/audit. | **fixed** — restricted to read-only verbs; disabled by default. |
| 5 | med | Audit result-row INSERT omitted NOT NULL `decision` → every result write fails on the real schema. | **fixed** — `AuditDecision.result` sentinel included in result rows. |
| 6 | med | Bolt double-confirm handshake broken (status/field-name contract mismatch). | **fixed** — Slack app aligned to backend `pending_confirm` + `confirm_token`/`confirm_expires_in_s`. |
| 7 | med | `set_power` had no per-station PA re-clamp; verbs.yaml comment falsely claimed one. | **fixed** — executor re-clamps against `GET PA ORD_PWR`; comment corrected. |
| 8 | med | Backend command await timeout (15s) shorter than deferred-reset recovery → reset/disable mis-audited as timeout. | **fixed** — per-verb timeout derived from the catalog (reset-causing get a long window). |
| 9 | med | `/slack/command` HTTP webhook omitted the channel/team allowlist. | **fixed** — allowlist enforced (deny-on-empty); endpoint off by default. |
| 10 | low | Nonce replay LRU count-bounded + decoupled from TTL → replay possible after eviction. | **fixed** — time-bounded nonce store (retains ≥ cmd_ttl_s). |
| 11 | low | Agent freshness accepted future-dated commands (symmetric ±ttl window). | **fixed** — asymmetric skew bound. |
| 12 | low | Agent spawned an unbounded coroutine per inbound cmd (gated by mTLS+ACL). | **fixed** — bounded semaphore. |
| 13 | info | `ResultWaiterRegistry.await_result` didn't self-clean the shielded future on timeout. | **fixed** — identity-safe cleanup + cancel. |

Findings 2/13 fold into 1/12. The remaining low/info notes (separate failed-confirm
counter) are documented as future hardening.
