# Full HA integration and whistle-lab add-on: plan

Status: **accepted**, 29 Nov 2026: D1 yes, D2 change the CPU type, D3 add-on first, D4 retire whistle.i once
the whole job is done. Follow-on: the add-on does OTA flashing. Job cards in ha-workspace `jobs/whistle-*.md`. Builds on the accepted [ha-integration-plan.md](ha-integration-plan.md) (build steps
5 to 9) and corrects it where the code has moved on. Nothing here is built yet.

## Where we are

| Layer | Today |
| --- | --- |
| Node (MQTT discovery) | Per-node device: `event.whistle_<node>_whistle`, Identify button, debug-stream switch, RSSI / heap / uptime / level sensors, `sw_version` = git rev, LWT availability. |
| `custom_components/whistle` v0 | Config flow (single entry, MQTT-discovered), options (dedup timings), cross-room dedup, house-wide `event.whistle` with `room`/`heard_by`, `ok`/`no_action`/`dup` feedback. No services, no pattern management. |
| whistle-lab server (CT 131, 10.0.2.8) | Recorder + analysis UI at whistle.i (gardenfacer SSO), device clip re-check, heartbeats, debug stream. **Patterns = labels with ≥2 recordings in dataset `default`** (audio templates). The device has no matcher; the server's verdict is the label. |
| HA (VM 103) | HAOS 17.2, so Supervisor and add-ons are available. Mosquitto add-on is the broker. |

So "just MQTT and triggers" is about right. The missing pieces are all about **the pattern library** and the
**server link**: HA can't see, add, rename or delete patterns, and HA can't reach the server at all (CT 131's
firewall only admits gardenfacer and the hypervisor).

## Correction to the accepted plan

The accepted plan made HA the pattern-library source of truth, storing **relative note sequences** pushed to
nodes over a retained topic. That assumed matching on the device. It doesn't happen there: the server matches
audio templates, and the templates are the recordings. Until matching moves on-device (open decision 4), the
library **is the server's `default` dataset**, and the integration should be a view and controller of it, not a
second copy. The note-sequence store and `whistle/patterns` topic wait until the device can use them.

**Decision for Charles (D1)**: accept that the server owns the library for now. Recommended.

## 1. What "full" means

Ordered by value for adding patterns, which is the point.

1. **Server link.** Integration talks HTTP to whistle-lab. With the add-on, the add-on announces itself through
   Supervisor discovery and the config flow fills in the URL with one click. Connectivity `binary_sensor`, server
   version `sensor`, repair issue when unreachable.
2. **Pattern library in HA's UI.** Each pattern is a **config subentry** of the Whistle entry (HA 2025.3+), so
   the integration page lists them with Add / Rename / Delete and no custom frontend. Subentries mirror the
   server's labels (n examples, note steps, f0). `event.whistle`'s `event_types` come from the library instead
   of "seen so far".
3. **Learn by whistling.** "Add pattern" subentry flow: pick a name and a node → node goes blue (`cmd:
   learn_start`) → whistle it 3 times → a progress step shows each take → server checks the takes agree, that
   no existing template already matches them (too close), and replays the stored rejected device clips and TV
   recordings against the new template to give a false-alarm estimate → accept or reject with a reason. Takes
   are recorded on the device mic, so templates match what the node hears. Recording from the phone page stays as
   the alternative.
4. **Device triggers.** "Whistle pattern *X* heard (in *room*)" in the automation editor's dropdowns, so
   automations don't need the template conditions in [ha-integration.md](ha-integration.md).
5. **Services.** `whistle.learn`, `whistle.delete_pattern`, `whistle.rename_pattern`, `whistle.play_pattern`
   (node plays it back; the server already serves `/api/device/patterns`), `whistle.identify`.
6. **Node diagnostics and fleet.** Mostly there via discovery. Add: firmware **`update` entity** with HTTP-pull OTA
   from the add-on (replaces the flasher CT 138 for routine flashes), repair issue on firmware/schema mismatch,
   `diagnostics.py` download (recent detections, groups, server reply).
7. Later, unchanged from the old plan: confirmation whistles, arming, honest `error` feedback, room blueprint,
   per-node gain offsets.

Node entities stay with MQTT discovery: it already works, and the firmware stays HA-agnostic.

## 2. The add-on

- **Packaging.** `addon/config.yaml` + `repository.yaml` in this repo; `image:` points at the GHCR image CI
  already builds (amd64 only), so HA pulls rather than builds. Version = release tag, so the add-on updates
  through the normal HA update UI. Add the repo URL in Settings → Add-ons → Repositories.
- **UI via Ingress.** The static pages already use relative `api/...` URLs, so they should work under the ingress
  prefix with few changes. Replaces whistle.i and its SSO route. ⚠️ Risk: the phone recorder needs the mic, and
  HA's ingress iframe may not grant `microphone`. Fallback: open the ingress URL top-level (same session), or keep
  recording on the device via learn. Test early.
- **Device-facing port.** Ingress needs HA auth, so the clip upload / heartbeat / stream / OTA endpoints get a
  plain host port (8000 on 10.0.1.2), still behind `X-Whistle-Token`. The board already reaches 10.0.1.2 for MQTT.
  Change `debug_server` in `secrets.ini` and OTA once.
- **Storage.** `/data` (= `WHISTLE_DATA_DIR`), included in HA backups and in PBS `daily-all` via VM 103. Dataset is
  small today (MBs); debug-stream audio can grow, so give it a retention option.
- **MQTT.** `services: mqtt:need` gives broker credentials from the Supervisor if the add-on ever needs to publish.
- **Migration.** Stop CT 131's updater, tar `/data/whistle` from CT 131 (recipe in ha-workspace's whistle host note),
  untar into the add-on's `/data` via the SSH add-on's docker access, check `/api/templates` matches, repoint the
  board, run both for a few days, then retire CT 131 and the whistle.i route (homelab-infra PR; its state volume
  VMID 9131 is kept until Charles says otherwise).
- ⚠️ **Blocker: VM 103's CPU type.** whistle-lab pins numpy ≥ 2.4, whose x86-64 wheels assume x86-64-v2 (to verify in
  step 0 by running the image on VM 103); VM 103's virtual CPU lacks it (the same SIGILL that killed Piper). homeserver's Ivy Bridge Xeon supports v2, so the fix
  is a Proxmox `cpu:` change on VM 103 plus one reboot (docs/infra/home-assistant.md in ha-workspace). The
  alternative is pinning numpy < 2.4 in the image, which the detector would tolerate but drags the dev stack.
  **Decision for Charles (D2).** Recommended: change the CPU type.
- **Load.** Re-checks are a fraction of a second per trigger; fine on VM 103. A full-clip replay for the
  false-alarm check runs only when learning.

## 3. Together or in sequence?

**Recommendation: do a minimal add-on first, then the integration on top of it.** Reasons:

- The integration needs to reach the server. Without the add-on that means a homelab-infra firewall hole from
  VM 103 to CT 131 and a hand-configured URL, both thrown away later.
- Supervisor discovery makes the config flow trivial, and the add-on's ingress page is where pattern analysis
  will live anyway.
- The add-on is small: the Dockerfile exists, it's a `config.yaml` and a migration. The risk is concentrated in
  two checks (CPU type, ingress mic) that are worth knowing before building on top.

Sequencing integration-first is still viable if D2 is refused or stalls: open the firewall hole and point the
integration at `http://10.0.2.8:8000`; every integration PR below carries over unchanged except the discovery
step.

## Task list (each a PR unless noted)

| # | Task | Repo |
| --- | --- | --- |
| 0 | VM 103 CPU type → `x86-64-v2-AES` and reboot (Charles, or me on his say-so) | homelab-infra / by hand |
| 1 | Add-on: `addon/` config, `repository.yaml`, ingress fixes, `/data`, host port 8000, release-tagged image in CI | Whistle-detection |
| 2 | Migrate dataset, repoint the board, run in parallel | ops, no PR |
| 3 | Integration ↔ server: HTTP client, Supervisor discovery step + manual URL, connectivity/version entities, repair | Whistle-detection |
| 4 | Pattern library: server CRUD endpoints (rename/delete label), subentries, services, `event_types` from library | Whistle-detection |
| 5 | Device triggers | Whistle-detection |
| 6 | Learn: server learn session + takes/closeness/false-alarm checks; firmware `learn_start` LED/prompt; subentry progress flow | Whistle-detection (incl. firmware) |
| 7 | Firmware `update` entity + HTTP-pull OTA from the add-on | Whistle-detection |
| 8 | Retire CT 131 and whistle.i | homelab-infra |
| 9 | Confirmation / arming / blueprint / gain offsets, as wanted | Whistle-detection |

Steps 1 to 5 are enough to add patterns from HA by recording on the phone page; 6 makes it whistle-only.

## Questions for Charles

- **D1**: server owns the pattern library until on-device matching? (recommend yes)
- **D2**: change VM 103's CPU type (one HA reboot), or pin numpy < 2.4? (recommend CPU type)
- **D3**: add-on first (recommended) or integration first with a firewall hole to CT 131?
- **D4**: after migration, is whistle.i (and the SSO route) retired, or kept as a read-only mirror? (recommend retire)

## Build plan for steps 3 to 7 (4 Dec 2026)

Checked against HA 2026.2.3 (the version `tests_ha` pins). Findings that shape it:

- Nothing posts Supervisor discovery yet: `run.sh` must `POST http://supervisor/discovery` (allowed because
  `discovery: [whistle]` is declared).
- HA core reaches the add-on at `http://<slug-with-dashes>:8000` from `172.30.32.1`, which `app.py`'s middleware
  refuses. Fix: an add-on API bearer token (`/data/api_token`), sent in the discovery payload.
- CI-built firmware has no secrets, and `settings::save()` drops NVS keys equal to the compiled defaults, so a
  `secrets.ini` board has empty NVS. Settings must be pinned into NVS before HTTP OTA (7a).
- Server errors must never block MQTT dedup (no `ConfigEntryNotReady` on server failure).

| PR | Scope |
| --- | --- |
| 3a | Server: API bearer token, `GET /api/status` (version, patterns etag), discovery POST from `run.sh` |
| 3b | Integration: `async_step_hassio` + manual URL/token, aiohttp client, coordinator, connectivity/version entities on a "Whistle" service device, `server_unreachable` repair |
| 4a | Server: `GET /api/patterns`, `PATCH`/`DELETE /api/labels/{dataset}/{label}` (delete moves to `trash`) |
| 4b | Integration: patterns as config subentries mirrored both ways (no sync loop), rename via reconfigure, services, `event_types` from library |
| 5 | Device triggers on the Whistle device: `heard` / pattern slug, optional area, via a `whistle_heard` bus event |
| 6a | Server learn session: takes from the node's device clips, leave-one-out agreement, closeness to existing templates, false-alarm replay |
| 6b | Firmware `learn_start`/`learn_stop` cmds, LED/beep prompts (hardware check) |
| 6c | "Add pattern" subentry flow with progress step and review (spike progress-in-subentry first) |
| 7a | Firmware: pin settings into NVS, OTA password and hostname in NVS (hardware check) |
| 7b | CI publishes secret-free firmware as GitHub Release assets; add-on caches and serves them |
| 7c | Firmware HTTP-pull OTA (`cmd: ota`, sha256 while streaming, progress topic, rollback) (hardware check) |
| 7d | Integration `update` entity per node (built; the `ota` cmd `url` became a path the node resolves against its server) |

Decisions: **D5 accepted** (Charles, 4 Dec 2026): secret-free firmware, per-node settings in NVS, public GitHub Release binaries. D6 (default unless Charles objects): delete = move to `trash`.
