# Mosquitto mTLS certificates

This directory holds the fleet PKI. The broker enforces **mutual TLS** on
`:8883` (`require_certificate true`) and maps each client cert's **CN to the
MQTT username** (`use_identity_as_username true`), which the ACL keys off of.

> **Nothing here is committed.** `.gitignore` excludes `*.key`, `*.crt`,
> `*.csr`, `*.srl`. Regenerate per environment with `gen-certs.sh`.

## Identities (CN == MQTT username)

| CN | Role | ACL grant |
|----|------|-----------|
| `quantar-backend` | Cloud backend | read all `quantar/+/...`, write `quantar/+/cmd` |
| `quantar-ha-bridge` | Home-Assistant bridge | read `quantar/+/alert`, `quantar/+/status` |
| `quantar-agent-<site>` | One per site Pi | readwrite `quantar/<site>/#` |

`server.crt` is the broker's own cert; its SAN must contain the hostname agents
dial (`HUB_HOSTNAME`).

## Generate

```bash
# CA + server + backend + ha-bridge + a cert per named site:
HUB_HOSTNAME=hub.example.net ./gen-certs.sh oviedo apopka
```

The script is **idempotent**: existing keys/certs are kept, so re-running to
**add** a site does not reissue the CA, server, or other agents. To force a
reissue, delete that pair (e.g. `rm server.crt server.key`) and re-run.

Generating an agent also syncs the Mosquitto ACL's managed agent block in
`../acl/acl.conf` (CN ↔ site subtree stay in lockstep).

## Distribute

* **Each Pi** gets only `ca.crt` + its own `quantar-agent-<site>.{crt,key}`.
* **Backend** uses `ca.crt` + `quantar-backend.{crt,key}` (mounted by compose).
* **HA bridge** (home Mosquitto) gets `ca.crt` + `quantar-ha-bridge.{crt,key}`.
* **`ca.key` never leaves this host** — keep it offline/secured; it can mint
  any identity in the fleet.

## Verify

```bash
openssl x509 -in server.crt -noout -text | grep -A1 'Subject Alternative'
openssl verify -CAfile ca.crt quantar-backend.crt
# End-to-end auth smoke test (broker must be up):
mosquitto_pub -h localhost -p 8883 \
  --cafile ca.crt --cert quantar-backend.crt --key quantar-backend.key \
  -t 'quantar/_health/cmd' -m ping -q 1
```

## Rotation

Leaf certs default to ~825 days (`DAYS_LEAF`). To rotate a leaf: delete its
`.crt`/`.key`, re-run `gen-certs.sh` (with the same site list), redistribute.
Rotating the CA means reissuing every leaf and redistributing `ca.crt`.
