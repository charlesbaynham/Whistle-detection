# MQTT protocol (schema v1, option A)

What the firmware (`firmware/src/ha_mqtt.cpp`) and the simulator (`tools/fake_node.py`) speak today.
Option A of [ha-integration-plan.md](ha-integration-plan.md) (MQTT discovery) plus the `feedback` topic that
the custom integration ([ha-integration.md](ha-integration.md)) sends. Other option C topics (`learn`,
`whistle/patterns`, ...) are in the plan and not implemented.

Node id = last 3 bytes of the Wi-Fi MAC in hex (`a1b2c3`); simulated nodes use `f00001`, `f00002`, ....
All device publishes are QoS 0 (PubSubClient's only publish QoS); subscriptions are QoS 1.

## Topics

| Topic | Dir | Retain | Payload |
| --- | --- | --- | --- |
| `whistle/<node>/status` | dev→HA | yes, also the LWT | `online` / `offline` |
| `whistle/<node>/info` | dev→HA | yes | `{"v":1,"node","host","fw","ip"}` |
| `whistle/<node>/detection` | dev→HA | no | see below; the event entity's state topic |
| `whistle/<node>/telemetry` | dev→HA | no | the 10 s heartbeat JSON (same body the debug server gets) |
| `whistle/<node>/feedback` | HA→dev | no | `{"v":1,"id":"<detection id>","result":"ok"\|"no_action"\|"dup"}`, from the integration, for the node's last detection; drives its beep (firmware/README.md) |
| `whistle/<node>/cmd` | HA→dev | no | `{"cmd":"identify"}`, `{"cmd":"reboot"}` (bare `identify`/`reboot` also accepted), `{"cmd":"debug_on"}` / `{"cmd":"debug_off"}` ([debug-stream.md](debug-stream.md)), `{"cmd":"ota",...}` ([OTA](#ota)), `{"cmd":"learn_start","session":"<id>","takes":3,"timeout_s":90}` / `{"cmd":"learn_stop"}` ([Learn mode](#learn-mode); started by the integration's add-pattern flow, [ha-integration.md](ha-integration.md)) |
| `whistle/<node>/learn` | dev→HA | no | `{"v":1,"active":true,"n":1,"takes":3}`: published on each change while in learn mode, and `active:false` when it ends |
| `whistle/<node>/ota` | dev→HA | yes | HTTP-pull OTA progress, see [OTA](#ota); `idle` with the running revision on every boot and connect |
| `whistle/<node>/debug` | dev→HA | yes | `ON` / `OFF`: debug mode, the state of the debug switch; republished on every connect |
| `homeassistant/status` | HA→dev | | `online` → node republishes discovery |

## Detection

One message per trigger, after the whistle-lab server has re-checked it:

```json
{"v":1,"event_type":"high_low_high","id":"3fa2-17","t":1795738098.782,"age_ms":1420,"level":24.5,
 "n_notes":3,"score":41.2,"label":"high_low_high","veto":null,"intervals":[4.98,-5.02]}
```

- `event_type`: the server's label (lower-cased, `[a-z0-9_]`, ≤ 32 chars), or `rejected` when the server
  rejected the clip. With no `debug_server` configured every ≥3-note trigger is sent as `trigger`. Upload
  failures send nothing.
- `id`: boot nonce + per-boot counter. `t`: Unix time of the whistle (SNTP; `0` if not synced yet).
  `age_ms`: time from the end of the whistle to publish (mostly the server round trip).
- `level`: loudest note's prominence over the band median, dB. Proxy for distance, used later to pick the room.
- `score`: server `rho`, `null` without a server. `veto`: the server's veto name, if any.
- Detections are not queued: if the broker is down at publish time the detection is dropped.

## Discovery

Retained, published on every connect and when HA sends `online`. One HA device per node, named after its
hostname. Each config sets `default_entity_id`, so entity ids follow the node id, not the device name, and two
nodes with the same hostname don't collide (needs HA 2025.10+; older HA used `object_id`). Entity ids only
apply when an entity is first created: rename or delete an existing one in HA to pick up a change.

| Entity | Topic | Notes |
| --- | --- | --- |
| `event.whistle_<node>_whistle` | `homeassistant/event/whistle_<node>/whistle/config` | `event_types` = `rejected`, `trigger`, plus every label seen so far |
| `button.whistle_<node>_identify` | `homeassistant/button/whistle_<node>/identify/config` | presses send `{"cmd":"identify"}`: 3 beeps + white LED for 5 s |
| `switch.whistle_<node>_debug_stream` | `homeassistant/switch/whistle_<node>/debug_stream/config` | debug mode ([debug-stream.md](debug-stream.md)): detection off, all audio streamed to the server; reverts after 10 min |
| `sensor.whistle_<node>_{rssi,heap,uptime_s,level_dbfs,band_median_db}` | `homeassistant/sensor/whistle_<node>/<key>/config` | diagnostic, from `telemetry`, expire after 45 s |

HA drops events whose type isn't declared, so on a new label the node adds it to its list (kept in NVS, at
most 16), republishes the event config, waits 0.5 s, then publishes the event.

## Learn mode

For adding a pattern ([addon.md](addon.md) "Learn sessions"). The integration creates the server session
(`POST /api/learn`, `node` = this node id), then sends `learn_start`. `session`, `takes` (1-10, default 3) and
`timeout_s` (10-600, default 90) are optional. Needs a `debug_server`; ignored in debug mode.

While learning the node's clips are takes, not detections: the trigger upload's meta carries `"node":"<node id>"`
(the `<node>` of these topics; the server also accepts `host`), the server answers
`{"detected":false,"learn":{"session":"<id>","n":<usable takes so far>,"ok":<bool>}}`, and the node publishes no
`detection`, sends no `feedback` beeps and ignores HA's `feedback`. Cooldown: there is none on the device, only the
0.5 s of silence that ends an event, so the next take can follow immediately. Cues: LED pulses blue and two rising
beeps on entry; per take the LED is green (`ok`) with `n` short beeps or red (bad take) with one low beep, and the
user whistles again. The mode ends after `takes` usable takes (rising triple), on `learn_stop` (silent) or after
`timeout_s` (two falling beeps); the `learn` topic reports each step.

## Using it in HA

With the integration installed, trigger on the house-wide `event.whistle` instead
([ha-integration.md](ha-integration.md)). Without it, per node:

```yaml
triggers:
  - trigger: state
    entity_id: event.whistle_a1b2c3_whistle
    not_from: unavailable
conditions:
  - condition: state
    entity_id: event.whistle_a1b2c3_whistle
    attribute: event_type
    state: high_low_high
actions:
  - action: light.toggle
    target: {entity_id: light.kitchen}
```

## OTA

`{"cmd":"ota","url":"/api/device/firmware/<rev>.bin","sha256":"<64 hex>","size":<bytes>,"rev":"<rev>"}` on
`cmd` makes the node pull that image over plain HTTP, sending its device token as `X-Whistle-Token`. `url` is a
path, resolved against the node's own server setting (`debug_server`), or an absolute `http://` URL whose
`host[:port]` equals that setting (compared case-insensitively, no default-port normalisation): the token never goes
to any other host. No server configured is `no_server`; an `https://` server or any other URL is `bad_url`. The node stops
the mic and detector and uploads, `Update.begin(size)`, streams the body into the inactive app slot while hashing
it, and requires the HTTP `Content-Length`, the byte count and the SHA-256 to match the command. On success it
publishes `rebooting`, says `offline` and restarts; on any failure it aborts (the running image is untouched),
publishes `error` and resumes normal operation. A bad or incomplete command only publishes `error`. While ArduinoOTA
is writing, or an earlier pull is pending, the answer is `error` / `busy`; ArduinoOTA in turn is not served during a pull.

`whistle/<node>/ota` (retained): `{"v":1,"state":"idle|downloading|verifying|rebooting|error","pct":N,"rev":"...","error":"..."}`.
`pct` is the download percentage (a message per 5%, or every 10 s); `rev` is the requested revision, or the
running one when `idle`; `error` appears only with `state` `error`: `bad_url`, `no_server`, `bad_sha256`, `bad_size`, `bad_rev`,
`busy`, `connect_<n>`, `http_<code>`, `size_mismatch`, `update_begin`, `timeout`, `connection_lost`, `flash_write`,
`sha256_mismatch`, `update_end`, or `rolled_back`. `error` stays retained until the next command or reboot.

Rollback: the new image runs on trial (bootloader app rollback). The node validates it once Wi-Fi, MQTT (if
configured) and the mic are up. If it resets before that, the bootloader boots the previous image again, which
publishes `error` / `rolled_back` (`rev` = the revision now running). A trial that never gets to Wi-Fi (e.g. the
node ends in the setup portal) is rolled back the same way on its next reset.

The running revision is `fw` in `whistle/<node>/info` (retained, republished on every boot): it equals the
requested `rev` once the pull has succeeded. The integration's update entity
([ha-integration.md](ha-integration.md#firmware-updates)) uses exactly this.

The cmd carries no secret, but anyone who can publish to `whistle/<node>/cmd` can flash the node: restrict write
access on the broker.

## Testing without a board

`uv run tools/fake_node.py --broker <host> --user <u> --password <p> --nodes 3` registers three simulated
nodes; Enter makes all of them report one whistle at different levels. `--remove` (same `--nodes`) clears
their retained topics afterwards, which makes HA delete the devices. An `ota` cmd walks through the simulated progress
states (a `sha256` of 64 zeros ends in `sha256_mismatch`). `tests/test_mqtt_protocol.py` checks the message builders.
