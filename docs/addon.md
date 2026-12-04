# whistle-lab as a Home Assistant add-on

The server (recorder, detector, device endpoints) packaged for HA OS. Plan and rationale:
[full-integration-plan.md](full-integration-plan.md).

## Install

Settings → Add-ons → Add-on store → ⋮ → Repositories → add `https://github.com/charlesbaynham/Whistle-detection`.
Install **Whistle lab**, set `device_token` (must match the nodes' `device_token` in `secrets.ini`; empty = open),
start it. The UI appears in the sidebar as **Whistle** (Ingress, behind HA login).

Needs an x86-64-v2 CPU (numpy). On VM 103 that is the `x86-64-v2-AES` CPU type.

## Ports and access

- Ingress: the full UI and API, only from the Supervisor's ingress proxy (`172.30.32.2`).
- Host port 8000: `/api/device/*` and `/health` only, for the nodes (`debug_server = <HA IP>:8000`). Every other
  path is refused there (`WHISTLE_UI_CLIENT` in [the Dockerfile](../Dockerfile)).

## API token and discovery

On start, `python -m whistle_lab.supervisor` ([run.sh](../addon/run.sh)) creates `/data/api_token` if missing and exports
it as `WHISTLE_API_TOKEN`. A client sending `Authorization: Bearer <token>` may use any `/api/` route from any
address (the UI itself still only through Ingress). It also POSTs `{service: whistle, config: {host, port, api_token}}`
to the Supervisor's `/discovery` on every start (failures are logged, never fatal), which makes HA offer the
integration, or update the URL and token of an existing entry. `GET /api/status` returns `version`, `patterns_etag`
(hash of the `default` dataset's templates) and `n_patterns`; the integration polls it, and fetches `GET /api/patterns`
(templates + `slug` + `n_recordings`) when the etag changes. `PATCH /api/labels/<dataset>/<label>` (`{"label": new}`)
relabels every recording (409 if the new label exists); `DELETE` moves them to the `trash` dataset, never erasing.

## Learn sessions

`POST /api/learn {label, node, takes: 3, timeout_s: 90}` → `{id}` (409 if the node has a live session, or `label`'s
slug already exists in `default`). While the session is `waiting`, every `/api/device/trigger` clip whose meta
`node` (the firmware sends the MQTT node id; `host` is also accepted) equals the session's `node` is a take, not a detection: it is stored
in the `learn-staging` dataset and the reply is `{"detected": false, "learn": {"session", "n", "ok"}}` (`n` = usable
takes so far; a take is usable if it has a >=3-note event). After `takes` usable takes the state goes `checking`, then
`done`, with `checks`:

- `agree`: leave-one-out, each take against the template of the others, with the production threshold and vetoes (`per_take`: `detected`, `rho`, `veto`);
- `too_close`: labels in `default` that detect any take;
- `false_alarms`: the new template over rejected `device-triggers` clips and datasets named `*neg*`/`*tv*`: `n` detections in `clips` clips, `hours` of audio, `per_hour`;
- `ok`: agree, nothing too close, and no false alarms.

`GET /api/learn/<id>` → `{state, label, node, takes: [{id, ok, reason?}], checks?}`, state one of `waiting`, `checking`,
`done`, `expired`, `cancelled`, `accepted`. `POST /api/learn/<id>/accept` (`{"force": true}` overrides failed checks) moves
the usable takes into `default`; `DELETE` cancels and discards them. Sessions live in memory (lost on restart), expire
after `timeout_s` or 10 minutes after `done`, and stay readable for an hour once ended.

## Data

`/data/whistle/<dataset>/` (same layout as `$WHISTLE_DATA_DIR` on the standalone server), included in HA backups
except `device-debug` (debug-stream audio) and `firmware` (re-downloadable image cache).

## Firmware images

CI publishes the secret-free `atom-echo-public` build on every `firmware/` change to `main` as GitHub Release
`fw-<rev>` (assets `whistle-<rev>.bin`, `manifest.json`). The server polls the releases API at startup and every
10 minutes (no token; offline is tolerated), downloads the newest `fw-*` image once, checks its sha256 against the
manifest and caches it in `/data/whistle/firmware/` (last 3 kept). `WHISTLE_FIRMWARE_REPO` (empty disables polling)
and `WHISTLE_FIRMWARE_RELEASES_URL` override the source.

- `GET /api/firmware/latest` (API token): `{rev, sha256, size, built_at}`, 404 before anything is cached.
- `GET /api/device/firmware/<rev>.bin` (`X-Whistle-Token`, also on the LAN port): the image, for the node's OTA pull.
- `POST /api/firmware` (API token, multipart `rev` + `image`): for a local build; computes the sha256 and becomes
  the latest until a newer release appears, e.g.
  `curl -H "Authorization: Bearer $TOKEN" -F rev=$(git rev-parse --short=7 HEAD) -F image=@firmware/.pio/build/atom-echo-public/firmware.bin $URL/api/firmware`.

## Releasing

The image is `ghcr.io/charlesbaynham/whistle-detection:<version>`, built from the Dockerfile's `addon` target by
CI on `main` when `version` in [addon/config.yaml](../addon/config.yaml) has no image yet. Bump `version` to
release; HA then offers the update. An existing version tag is never overwritten.

## Installed on VM 103 (Home Assistant), 4 Dec 2026

Slug `95a37dc0_whistle_lab`, container `app_95a37dc0_whistle_lab` (this Supervisor names add-on containers
`app_…`, and `ha addons` is now `ha apps`). From a session, with no SSH into HAOS, the Supervisor CLI is reachable
from homeserver: `qm guest exec 103 -- docker exec hassio_cli ha store add <repo url>` / `ha apps install|start|info`.

Datasets were copied from CT 131 (the whistle recorder) as one tar, streamed in 1 MB chunks through
`qm guest exec 103 --pass-stdin 1 -- docker exec -i app_95a37dc0_whistle_lab sh -c 'cat >> /data/mig.tar'`
(the guest agent caps stdin at 1 MiB per call), checked by sha256, extracted into `/data/whistle`. File counts
match per dataset and `/api/templates` is identical through Ingress.
