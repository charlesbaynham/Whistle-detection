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

## Data

`/data/whistle/<dataset>/` (same layout as `$WHISTLE_DATA_DIR` on the standalone server), included in HA backups
except `device-debug` (debug-stream audio).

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
