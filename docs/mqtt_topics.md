# MQTT topic design & Home Assistant bridge

Canonical topic table and payloads are in [`../SPEC.md`](../SPEC.md) §2–3. This
doc covers the *operational* design: QoS/retain rationale, the per-site security
ACL, and the Home Assistant bridge that lets a **separate** HA instance consume
critical alerts without touching the rest of the firehose.

## Topic tree (recap)

```
quantar/<site>/telemetry     QoS0  no-retain   health firehose (10–30 s)
quantar/<site>/status        QoS1  RETAIN      LWT/birth (online|offline)
quantar/<site>/event         QoS1  no-retain   discrete edges
quantar/<site>/alert         QoS1  RETAIN      critical-only  <-- bridged to HA
quantar/<site>/cmd           QoS1  no-retain   backend -> agent
quantar/<site>/cmd/result    QoS1  no-retain   agent -> backend
```

### Why these QoS/retain choices
* **telemetry QoS0/no-retain** — high rate, last-value is replaced by the next
  sample within seconds; durability not worth the overhead. Grafana/Timescale is
  the history of record.
* **status RETAIN** — a subscriber connecting after the fact must immediately
  know online/offline. LWT publishes `offline` (retained) automatically when the
  Pi drops; birth overwrites with `online`.
* **alert RETAIN** — HA (and dashboards) must see the *current* critical state on
  (re)connect, not wait for the next edge. Each `kind` is a retained "latch":
  publish `active:true` when it trips, `active:false` (same topic) when it clears.
* **cmd/result no-retain** — commands must never be redelivered after a broker or
  client restart (a retained `reset` replayed on reconnect would be dangerous).
  Combined with the agent's `cmd_ttl_s` + nonce replay guard, this is fail-safe.

## Per-site isolation (Mosquitto ACL)

Each Pi authenticates with its own client certificate; the CN encodes the site
(`quantar-agent-<site>`). The dynamic-security / ACL rules (see
`../cloud/mosquitto/`) grant:

```
# A site's agent: full control of ITS OWN subtree only
user quantar-agent-oviedo
  topic readwrite quantar/oviedo/#

# The backend (CN=quantar-backend): read all, publish only commands
user quantar-backend
  topic read    quantar/+/telemetry
  topic read    quantar/+/status
  topic read    quantar/+/event
  topic read    quantar/+/alert
  topic read    quantar/+/cmd/result
  topic write   quantar/+/cmd

# The HA bridge account (CN=quantar-ha-bridge): read alerts only
user quantar-ha-bridge
  topic read    quantar/+/alert
  topic read    quantar/+/status
```

A compromised site cert can neither command another site nor read its traffic.

## Home Assistant bridge

HA stays on **its own** Mosquitto at home. We bridge **only** `quantar/+/alert`
(and `status`) from the cloud broker to HA's broker — one-way, read-only — so the
firehose, commands, and audit traffic never leave the hub. Two options:

### Option A (preferred): broker-to-broker bridge, cloud → home

Add to the **home** Mosquitto (`/etc/mosquitto/conf.d/quantar-bridge.conf`):

```conf
connection quantar-cloud
address hub.example.net:8883
bridge_protocol_version mqttv311
bridge_insecure false
bridge_cafile  /etc/mosquitto/certs/ca.crt
bridge_certfile /etc/mosquitto/certs/quantar-ha-bridge.crt
bridge_keyfile  /etc/mosquitto/certs/quantar-ha-bridge.key
remote_clientid quantar-ha-bridge
# in-only, prefix-clean: pull alerts + status, do not push anything back
topic alert  in 1 quantar/+/ quantar/+/
topic status in 1 quantar/+/ quantar/+/
cleansession false
start_type automatic
restart_timeout 15
notifications false
```

The cloud broker's ACL pins `quantar-ha-bridge` to read `quantar/+/alert` and
`quantar/+/status` only (above). HA's MQTT integration then sees retained
`quantar/<site>/alert` messages on its local broker and you build automations /
template binary_sensors off them. Example HA sensor:

```yaml
# configuration.yaml (Home Assistant)
mqtt:
  binary_sensor:
    - name: "Oviedo repeater critical"
      state_topic: "quantar/oviedo/alert"
      value_template: "{{ value_json.active }}"
      payload_on: true
      payload_off: false
      json_attributes_topic: "quantar/oviedo/alert"
      device_class: problem
    - name: "Oviedo repeater online"
      state_topic: "quantar/oviedo/status"
      value_template: "{{ value_json.state }}"
      payload_on: "online"
      payload_off: "offline"
      device_class: connectivity
```

### Option B: point HA's MQTT integration directly at the cloud broker

Give HA the `quantar-ha-bridge` cert and subscribe to `quantar/+/alert`. Simpler
(no second broker hop) but HA now depends on the cloud broker being reachable and
shares a broker with the fleet. Option A keeps HA fully autonomous, which is the
whole reason HA is a *secondary, additive* subscriber.

## Rate / sizing notes
* telemetry ~250–500 B/site at 0.05–0.1 Hz → trivial.
* Backend ingest is idempotent on `(site, ts, seq)`; out-of-order tolerated.
* Set Mosquitto `max_inflight_messages` and per-client `max_queued_messages`
  modestly; nothing here needs deep queues.
