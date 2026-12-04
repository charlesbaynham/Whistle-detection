# Whistle detection

Goal: a small ESP32 device that listens for whistled patterns and triggers Home Assistant actions.
False-positive rejection is the priority.

- `src/whistle_lab/`, `tests/`, `notebooks/`: Python prototype. FastAPI recorder + detector
  (whitened spectrogram, Viterbi track search, template bank, χ²/path vetoes). See README.md.
  `uv sync`, `uv run pytest`. Packaged as the HA add-on (`addon/`, docs/addon.md); image built by CI from `main` (see `.github/workflows/image.yml`).
- `firmware/`: PlatformIO project for the M5Stack ATOM Echo (ESP32-PICO-D4, 4 MB flash, no PSRAM,
  PDM mic). See `firmware/README.md` for pins and build. The device runs a cheap ≥3-note trigger
  (`firmware/lib/whistle_dsp`, a port of `notes.device_events`) and uploads clips; the server re-checks them.
- Home Assistant: MQTT. Plan (accepted 27 Nov 2026) in `docs/ha-integration-plan.md`; wire format in
  `docs/mqtt.md`. Option A is built: the device does MQTT discovery (per-node event entity, Identify button,
  diagnostic sensors) from `firmware/src/ha_mqtt.cpp`. Option C has started: the custom integration
  `custom_components/whistle` (docs/ha-integration.md) dedups across rooms into `event.whistle` and sends
  feedback; pattern library etc. next. Design for several room nodes throughout. `tools/fake_node.py`
  simulates nodes on a broker. HA tests live in `tests_ha/` with their own requirements (not `uv sync`).
- Firmware updates: USB once, then ArduinoOTA over the LAN (HTTP pull OTA later for many nodes).

## Working here

- The user is an expert Python / embedded C++ developer. Be concise; don't over-explain.
- Documentation-only changes (`docs/`, README, CLAUDE.md, skill docs) may be committed and pushed straight to
  `main` without a PR or approval. Code and firmware changes still go via PR for Charles to merge.
- Prefer zero extra wiring and minimal hardware fiddling.
- Firmware builds in a cloud session (`pio run` in `firmware/`). **To flash the board from a cloud session just run
  `scripts/flash.sh`** (OTA via the flasher container, verifies the reboot; first run in a session needs the 3 secret
  fetches it tells you about; see `flash-board`). Don't hand-roll flashing steps. Never claim a firmware change works on hardware until it has been flashed
  and its serial output or behaviour checked.
- Merging firmware changes to `main` flashes the board automatically (webhook on the flasher runs `scripts/ci-flash.sh`; see `flash-board`).
- Secrets (Wi-Fi, OTA password) live in `firmware/secrets.ini`, which is gitignored. Never commit it.
  Fetch it with the Secret Server's `get_whistle_secrets_ini` (see `flash-board`).

- After writing each pull request, check whether `README.md` is still accurate (components, deployment, add-on
  steps, docs index) and update it in the same PR if not.

## Skills

Turn anything done more than once into a skill in `.claude/skills/<name>/SKILL.md`, and keep
existing skills correct when the procedure changes. When you finish a task that used a skill and
found it wrong or incomplete, fix the skill in the same PR. Current skills:

- `flash-board`: invoke whenever a board is flashed (USB or OTA). Cloud OTA is `scripts/flash.sh` (board at fixed IP
  10.0.1.52, flasher CT 138); the skill covers USB and failures.
- `device-debug-server`: run whistle-lab on the laptop to receive device triggers and heartbeats.
- `port-detector-stage`: move detector code from Python to `firmware/lib/whistle_dsp` with a comparison test.
- `mqtt-check`: test the MQTT/HA link with a local broker or simulated nodes, without a board.

Likely future skills: capturing audio from the device for the dataset.
