# Home Assistant integration (`custom_components/whistle`)

Option C, v0 (build step 4 of [ha-integration-plan.md](ha-integration-plan.md)). The nodes keep doing their own
MQTT discovery (option A, [mqtt.md](mqtt.md)); the integration listens to all of them and turns one whistle,
heard by several rooms, into one house-wide event, and mirrors the server's pattern library.

## Install

HACS → Custom repositories → this repo, type Integration; or copy `custom_components/whistle` into HA's
`config/custom_components/`. Restart, then Settings → Devices & services → Add → Whistle (it is also offered
once a node's `whistle/<node>/info` appears). Needs the MQTT integration and HA 2025.10+. HACS offers the repository's default-branch commit as the version: the
CI firmware releases (`fw-<rev>`) are pre-releases and HACS ignores them.

Put each node's device (`whistle-…`, created by its discovery) in the Area of the room it is in. The Area
name is the room; the firmware knows nothing about rooms.

## What it does

- Subscribes to `whistle/+/status` (tracks which nodes are online) and `whistle/+/detection`.
- Drops `rejected`, redelivered ids, wrong schema and detections whose `t` is more than `max_age_s` from now.
- Groups detections of the same type from different nodes whose `t` are within `match_s` (by arrival time
  within `collect_s` if a node's clock isn't synced). A group closes when every online node has reported or
  after `collect_s`.
- Winner = highest `level`. `room_confident` is false when the runner-up is within `confident_db`.
- Fires `event.whistle` with `event_type` = pattern name and attributes `room`, `area_id`, `room_confident`,
  `node`, `level`, `score`, `heard_by` (every node, loudest first). New pattern names are added to the
  entity's `event_types` as they appear and persisted.
- Publishes `whistle/<node>/feedback`: `ok` to the winner when an enabled automation on `event.whistle`
  names the pattern anywhere in its config (or names no known pattern, i.e. a catch-all), else `no_action`;
  `dup` to every other node. It reads the config text, so a pattern built up in a template won't count.

## Server connection

When the Whistle lab add-on starts it announces itself through Supervisor discovery, and HA offers (or silently
updates) the integration with the add-on's URL and API token ([addon.md](addon.md#api-token-and-discovery)). Without
the add-on, set them by hand: Whistle → ⋮ → Reconfigure (URL, token; checked against `/api/status`).

With a URL configured, the integration polls `/api/status` every 30 s and adds a **Whistle** service device holding
`event.whistle`, a *Server connected* connectivity sensor and a *Server version* diagnostic sensor. After 3 failed
polls in a row a `server_unreachable` repair is raised; it clears on the next success. The server never gates setup
or MQTT dedup: with it down, whistles are still grouped and fired. Without a URL there are no server entities.

## Pattern library

The server's `default` dataset patterns (`GET /api/patterns`: the template info plus `slug`, the event type the
firmware derives from the label, and `n_recordings`) are mirrored as **pattern subentries** of the config entry:
`unique_id` = slug, title = label. The coordinator refetches whenever `patterns_etag` changes, adding, retitling
and removing subentries to match; the server wins. Two labels with the same slug collapse to the first.

- **Delete** a subentry (⋮ on the pattern) or call `whistle.delete_pattern`: the server
  `DELETE /api/labels/default/<label>` moves the recordings to the `trash` dataset with `deleted_label`,
  `deleted_from`, `deleted_at` in their metadata, so it can be undone by hand. Nothing is erased. If the server call
  fails the subentry comes back on the next poll.
- **Rename**: the subentry's *Reconfigure* or `whistle.rename_pattern` (`PATCH /api/labels/default/<label>`; 409
  if the name exists). The event type changes with the slug; automations naming the old type need editing.
- **Add by whistling** (the subentry's *Add pattern*): pick a name and an online node (the nodes whose
  `whistle/<node>/status` is `online`). The flow `POST`s `/api/learn` (3 takes, 90 s; 409 = name taken or node busy,
  shown on the form), publishes `{"cmd":"learn_start","session":id,"takes":3,"timeout_s":90}` to the node and shows a
  progress step while polling `GET /api/learn/<id>` every second (progress = usable takes / 3). When the session is
  `done` a menu shows the checks (agreement of the takes, patterns too close, false alarms per hour) with *Add pattern*
  (checks passed), *Add anyway* (checks failed, sends `force`) or *Discard*. Accepting creates the subentry directly
  (the coordinator already knows the slug, so the next etag poll does not add it again). Discard, expiry, a lost
  session (the add-on restarted), a closed dialog or a server error `DELETE` the session and publish `{"cmd":"learn_stop"}`.
- `event.whistle` `event_types` = library slugs plus every type already heard.
- Subentry changes never reload the entry; changing options or the server URL/token does.

Services (`custom_components/whistle/services.yaml`): `whistle.rename_pattern` (`pattern` = slug, `label`),
`whistle.delete_pattern` (`pattern`), `whistle.identify` (`node`: publishes `{"cmd":"identify"}` to
`whistle/<node>/cmd`, the Identify button's payload), `whistle.learn` (`label`, `node`: starts a learn session and
publishes `learn_start` like the flow does; returns `{"session": id}` as the service response. It does not review or
accept: use the flow, or `/api/learn/<id>/accept`).

Options (Configure on the integration): `collect_s` 1.5, `match_s` 0.4, `confident_db` 3, `max_age_s` 6.

## Firmware updates

With a server configured, every node seen on `whistle/+/status` gets an **update entity**
(`update.whistle_<node>_firmware`) on the node's own MQTT device (matched by the discovery identifier
`whistle_<node>`; the entity is added to that device, it does not own it). Without a server there are none.

The entity sets `device_entry` to the MQTT device from the device registry rather than giving `device_info`, which
on recent HA creates a second device owned by this integration. If MQTT discovery has not created the device yet, the
entity is added when it appears. Setup also removes this entry from any `mqtt`-identified device an earlier version
created.

- `installed_version` = `fw` of `whistle/<node>/info`; `latest_version` = `rev` of the server's
  `GET /api/firmware/latest` ([addon.md](addon.md#firmware-images)), fetched with the status poll but at most every
  10 minutes. Revisions are git hashes, so any difference (a dirty `+` build included) is an update; there is no
  downgrade check. No image on the server: state unknown.
- **Install** publishes `{"cmd":"ota","url":"/api/device/firmware/<rev>.bin",...}` to `whistle/<node>/cmd` (the path
  is resolved by the node against its own server setting, [mqtt.md](mqtt.md#ota)) and waits up to 3 minutes for the
  node to report `fw` = that revision. A `state: error` on `whistle/<node>/ota` (`sha256_mismatch`, `busy`,
  `rolled_back`, ...) or the timeout fails the service call with that message.
- `in_progress` / `update_percentage` follow `whistle/<node>/ota` (`downloading`, `verifying`) and cover the whole
  install call. The entity does not go unavailable with the server or the node; an install on an offline node times out.
- The node must already run a build with HTTP-pull OTA, and its `debug_server` must be the add-on's LAN address
  (`host:8000`), not the ingress or a TLS address. Flash it once the old way ([flash-board](../.claude/skills/flash-board/SKILL.md)).

## Automations

Use the Whistle device's trigger: **Device → Whistle → "<pattern> whistled"**, optionally with **Only in this area**.

```yaml
triggers:
  - trigger: device
    domain: whistle
    device_id: <Whistle service device>
    type: heard
    subtype: high_low_high   # pattern slug
    area_id: kitchen         # optional; omit for house-wide
actions:
  - action: light.toggle
    target: {area_id: "{{ trigger.event.data.area_id }}"}
```

Subtypes are the library slugs plus every type already heard. Triggers exist only on the Whistle service device,
not on the node devices. They fire from the `whistle_heard` bus event, fired together with `event.whistle`:
`pattern`, `room`, `area_id`, `room_confident`, `node`, `level`, `score`, `heard_by`. Feedback to the nodes
counts these automations like ones triggered on `event.whistle`. A template on `event.whistle`'s attributes
(`trigger.to_state.attributes.event_type`, `.room`) still works.

## Not yet

Learning new patterns, confirmation, per-node gain offsets, a repair for nodes running an old revision.

## Tests

`tests/test_dedup.py` (grouping, runs with the main suite) and `tests_ha/` (the integration against HA's MQTT
mock and `aioclient_mock`; own requirements):

```sh
python -m venv /tmp/havenv && /tmp/havenv/bin/pip install -r tests_ha/requirements.txt
cd tests_ha && /tmp/havenv/bin/python -m pytest -q
```

End to end with a real HA and the simulated nodes: see the `mqtt-check` skill.
