#!/usr/bin/env bash
# Quantar Fleet — mTLS PKI generator.
#
# Creates (idempotently) a private CA, a broker server cert, and client certs
# for the backend, the HA bridge, and each site agent you name. The CN of each
# client cert encodes its fleet identity, which becomes the MQTT username under
# `use_identity_as_username true`:
#
#     quantar-backend            -> backend (read all, write quantar/+/cmd)
#     quantar-ha-bridge          -> HA bridge (read alert+status)
#     quantar-agent-<site>       -> site agent (rw quantar/<site>/#)
#
# It also keeps the Mosquitto ACL's managed agent block (../acl/acl.conf) in
# lockstep: minting quantar-agent-oviedo appends the matching
# `user quantar-agent-oviedo / topic readwrite quantar/oviedo/#` stanza.
#
# Usage:
#     ./gen-certs.sh oviedo apopka            # CA + server + backend + bridge
#                                             #   + agents for oviedo, apopka
#     HUB_HOSTNAME=hub.lan ./gen-certs.sh ovi # override server SAN/CN
#
# Idempotent: existing keys/certs are kept (re-run to ADD sites without
# reissuing). Delete a .crt/.key pair to force regeneration of that one.
set -euo pipefail

# --- locations -------------------------------------------------------------
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CERT_DIR="$SCRIPT_DIR"
ACL_FILE="$SCRIPT_DIR/../acl/acl.conf"

# --- tunables --------------------------------------------------------------
DAYS_CA="${DAYS_CA:-3650}"        # 10y CA
DAYS_LEAF="${DAYS_LEAF:-825}"     # ~27mo leaf (within common CA/B limits)
KEY_BITS="${KEY_BITS:-4096}"
HUB_HOSTNAME="${HUB_HOSTNAME:-hub.example.net}"

# ACL managed-block markers (must match acl.conf exactly).
ACL_BEGIN='# >>> QUANTAR-FLEET AGENTS BEGIN (managed by gen-certs.sh) >>>'
ACL_END='# <<< QUANTAR-FLEET AGENTS END <<<'

umask 077
cd "$CERT_DIR"

log() { printf '  %s\n' "$*" >&2; }

# --- CA --------------------------------------------------------------------
gen_ca() {
  if [[ -f ca.crt && -f ca.key ]]; then
    log "CA exists — keeping ca.crt / ca.key"
    return
  fi
  log "Generating CA (${DAYS_CA}d) ..."
  openssl genrsa -out ca.key "$KEY_BITS"
  openssl req -x509 -new -nodes -sha256 -key ca.key -days "$DAYS_CA" \
    -subj "/O=Quantar Fleet/CN=Quantar Fleet CA" \
    -out ca.crt
}

# --- server cert (SAN = hub hostname) --------------------------------------
gen_server() {
  if [[ -f server.crt && -f server.key ]]; then
    log "Server cert exists — keeping server.crt / server.key"
    return
  fi
  log "Generating server cert for SAN=${HUB_HOSTNAME} (${DAYS_LEAF}d) ..."
  openssl genrsa -out server.key "$KEY_BITS"
  openssl req -new -sha256 -key server.key \
    -subj "/O=Quantar Fleet/CN=${HUB_HOSTNAME}" \
    -out server.csr
  cat > server.ext <<EOF
basicConstraints=CA:FALSE
keyUsage=digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=DNS:${HUB_HOSTNAME},DNS:localhost,IP:127.0.0.1
EOF
  openssl x509 -req -sha256 -in server.csr -CA ca.crt -CAkey ca.key \
    -CAcreateserial -days "$DAYS_LEAF" -extfile server.ext -out server.crt
  rm -f server.csr server.ext
}

# --- generic client cert ----------------------------------------------------
# $1 = CN (== filename stem == MQTT username)
gen_client() {
  local cn="$1"
  if [[ -f "$cn.crt" && -f "$cn.key" ]]; then
    log "Client cert '$cn' exists — keeping"
    return
  fi
  log "Generating client cert CN=$cn (${DAYS_LEAF}d) ..."
  openssl genrsa -out "$cn.key" "$KEY_BITS"
  openssl req -new -sha256 -key "$cn.key" \
    -subj "/O=Quantar Fleet/CN=${cn}" \
    -out "$cn.csr"
  cat > "$cn.ext" <<EOF
basicConstraints=CA:FALSE
keyUsage=digitalSignature,keyEncipherment
extendedKeyUsage=clientAuth
EOF
  openssl x509 -req -sha256 -in "$cn.csr" -CA ca.crt -CAkey ca.key \
    -CAcreateserial -days "$DAYS_LEAF" -extfile "$cn.ext" -out "$cn.crt"
  rm -f "$cn.csr" "$cn.ext"
}

# --- regenerate the ACL managed agent block from the site list -------------
# Reads ALL existing quantar-agent-*.crt in the cert dir so the ACL reflects
# every provisioned site, not just the ones named on this invocation.
sync_acl_agents() {
  [[ -f "$ACL_FILE" ]] || { log "WARN: ACL file not found at $ACL_FILE — skipping ACL sync"; return; }
  if ! grep -qF "$ACL_BEGIN" "$ACL_FILE" || ! grep -qF "$ACL_END" "$ACL_FILE"; then
    log "WARN: ACL managed-block markers missing — skipping ACL sync"
    return
  fi

  local block
  block="$(mktemp)"
  {
    echo "$ACL_BEGIN"
    local found=0
    local f cn site
    for f in quantar-agent-*.crt; do
      [[ -e "$f" ]] || continue
      cn="${f%.crt}"                 # quantar-agent-<site>
      site="${cn#quantar-agent-}"    # <site>
      echo "user $cn"
      echo "topic readwrite quantar/$site/#"
      echo ""
      found=1
    done
    if [[ "$found" -eq 0 ]]; then
      echo "# (no sites provisioned yet — run ./certs/gen-certs.sh <site> ...)"
    fi
    echo "$ACL_END"
  } > "$block"

  # Replace the inclusive BEGIN..END region in-place.
  local out
  out="$(mktemp)"
  awk -v begin="$ACL_BEGIN" -v end="$ACL_END" -v blockfile="$block" '
    $0 == begin { while ((getline line < blockfile) > 0) print line; skip=1; next }
    $0 == end   { skip=0; next }
    skip != 1   { print }
  ' "$ACL_FILE" > "$out"
  cat "$out" > "$ACL_FILE"
  rm -f "$block" "$out"
  log "ACL agent block synced -> $ACL_FILE"
}

# === main ==================================================================
gen_ca
gen_server
gen_client quantar-backend
gen_client quantar-ha-bridge

for site in "$@"; do
  if [[ ! "$site" =~ ^[a-z0-9-]+$ ]]; then
    log "ERROR: site slug '$site' must match [a-z0-9-]+ (SPEC §2)"; exit 2
  fi
  gen_client "quantar-agent-$site"
done

sync_acl_agents

# Lock down private keys; certs/CA are world-readable.
chmod 600 ./*.key 2>/dev/null || true
chmod 644 ./*.crt 2>/dev/null || true

cat >&2 <<EOF

Done. Artifacts in: $CERT_DIR
  ca.crt / ca.key            the fleet CA (keep ca.key OFFLINE/secured)
  server.crt / server.key    broker cert (SAN=${HUB_HOSTNAME})
  quantar-backend.{crt,key}  backend client identity
  quantar-ha-bridge.{crt,key} HA bridge client identity
  quantar-agent-<site>.{crt,key} per-site agent identities

Next steps:
  1) Verify the server SAN matches what agents dial:
       openssl x509 -in server.crt -noout -text | grep -A1 'Subject Alternative'
     If wrong, re-run with HUB_HOSTNAME=<host> after deleting server.crt server.key.
  2) Bring the broker up:  docker compose up -d mosquitto
  3) Distribute to each Pi (over a secure channel) ONLY its own files:
       ca.crt  quantar-agent-<site>.crt  quantar-agent-<site>.key
  4) Give the backend container: ca.crt + quantar-backend.{crt,key}
     (already mounted via docker-compose from this dir).
  5) For the HA bridge: copy ca.crt + quantar-ha-bridge.{crt,key} to the HOME
     Mosquitto and configure the bridge per docs/mqtt_topics.md (Option A).
  6) NEVER commit *.key. NEVER ship ca.key to a Pi.
EOF
