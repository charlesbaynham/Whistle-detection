# Firmware: M5Stack ATOM Echo

PlatformIO, Arduino framework (arduino-esp32 2.x on `espressif32@6.9.0`). A cheap on-device trigger:
it forwards candidate clips to a whistle-lab server, which runs the full detector on them. Joins Wi-Fi and
accepts ArduinoOTA uploads.

Speaker: when a trigger's verdict arrives it beeps, three rising tones for a detection. A rejection is silent (red LED only); a
failed server check (no Wi-Fi, connect error, timeout, non-200) is three low falling tones + red LED. The mic is off for that ~0.7 s. With MQTT, a detection's beep waits for HA's
`feedback` (docs/mqtt.md): rising = `ok`, two flat + amber = `no_action` (no automation for that pattern),
silent = `dup` (a louder room took it), silent + red LED = no answer within 2.5 s.

Button: a press plays back every registered pattern (a label with ≥2 recordings in the server's `default`
dataset) at its own pitch and rhythm, each after a short 700 Hz cue, so people can hear and practise them.
Another press stops it. The list comes from `GET /api/device/patterns` (plain text, one pattern per line,
`label hz:ms:onset_ms ...`), is fetched at boot, every 10 min and after each press, and cached in NVS (namespace
`pat`), so the button works with the server down. No cache: amber LED, no sound. The mic is off during playback.
Needs `debug_server`.

LED: blue at boot, then blue brightness = mic level. Amber while a clip uploads, then 1.5 s green
(server detected a pattern) or red (rejected, or upload failed). White while the button is held,
magenta during OTA.

## Setup portal (Wi-Fi, MQTT and server settings without reflashing)

Settings live in NVS (`cfg` namespace) and are the source of truth. On first boot of a build that has not done so
yet (NVS key `pinned` absent) the board writes every field into NVS from the effective values (build-time
`secrets.ini` defaults overlaid by any saved override) and logs `settings pinned to NVS`. After that
the board no longer depends on what the image was built with, so it can be flashed with the secret-free
`atom-echo-public` image (below) and keep its Wi-Fi, MQTT, token and OTA password. Fields: Wi-Fi SSID and
password, MQTT host/port/user/password, server (`debug_server`, e.g. `10.0.1.2:8000`), device token, hostname
(default `whistle-<last 3 MAC bytes>` when none is compiled in) and OTA password.

Setup mode is an access point `whistle-echo-setup-xxxx` (WPA2, password = the OTA password; open if that is
shorter than 8 characters) with a captive web form at `http://192.168.4.1/`. LED breathes amber (red when marked
fields failed) and two short beeps + a rising one play on entry. ArduinoOTA also runs there, so a bad build can be
replaced over the AP without USB. It opens when:

- the button is held for 2 s while powering up (white LED while holding): the way in when Wi-Fi works;
- nothing is configured (no SSID in NVS);
- the saved Wi-Fi never came up on 3 boots in a row (the 30 s watchdog reboots; the counter is in NVS `boot`).
  It retries the saved network every 5 min of portal idle, so a router that boots slower than the board recovers;
- just-saved settings failed verification (below).

Save writes NVS and reboots in verify mode: join Wi-Fi (20 s), connect to the broker, TCP-connect to the server.
Any failure is recorded (which fields) before rebooting into setup mode, which shows the entered values with the
failed ones in red: SSID not found, password rejected, broker unreachable (host/port), broker login refused
(user/password), server unreachable. Passwords are never echoed; blank keeps them. "Use built-in defaults"
forgets NVS and re-pins the build's defaults (empty on `atom-echo-public`, so it reopens setup). A portal left idle for 10 min (not when nothing is configured) reboots into normal
operation. Runtime outages never open the portal on their own except via the 3-boots rule above.

## Trigger

`lib/whistle_dsp/` is a streaming port of the v1 note-sequence detector, `notes.device_events` in the
Python package. Per 16 ms hop: 512-point Hann FFT, then a tonal gate in 700–4000 Hz (prominence > 20 dB,
concentration > 0.5, subharmonic < −10 dB). Gated frames are joined into notes, and the notes into
events that end after 0.5 s of silence. An event of ≥3 notes is a trigger. The device doesn't match
patterns; false positives are cheap because the server re-checks every clip. DSP costs ~0.6 ms per 16 ms
frame (`dsp_us_*` in the heartbeat). `tests/test_device_port.py` checks it against the
Python on synthetic whistles and on any recordings in `data/default`.

Audio goes through a DC blocker into a ring buffer (32 KB heap blocks, allocated after Wi-Fi: with a
plain-HTTP server 4 fit, 4.1 s, leaving ~80 KB free; with `https://` only 3, 3.1 s, because the TLS
handshake takes ~60 KB). On a trigger, the
clip from 0.25 s before the first note to 0.25 s after the last (capped at 4 s) is streamed from the
ring, without a copy, by a network task on core 0. The mic never stops. If the writer laps the upload,
the clip is flagged `overrun`. Do not use `https://` for now: heartbeats succeed but clip uploads stall
and fail for lack of memory (seen 2026-11-27).

## Debug server

`debug_server = host:port` or `https://host` in `secrets.ini` (empty: no uploads; optional `device_token` is sent as `X-Whistle-Token` and must match the server's `WHISTLE_DEVICE_TOKEN` env var). The device POSTs:

- `/api/device/trigger`: the WAV plus JSON (`node` = the MQTT node id, notes with start/dur/Hz/prominence/concentration,
  intervals, timings, heap, RSSI, firmware rev). The server saves it to dataset `device-triggers`,
  runs `detect.detect` against the `default` templates and replies `{detected, label, rho, veto}`.
- `/api/device/heartbeat` every 10 s: frame, note, event and trigger counts, tonal fraction, level,
  band noise floor, DSP µs, longest gap between mic reads, heap, RSSI. Appended to `$WHISTLE_DATA_DIR/device-heartbeats.jsonl`.

- Debug mode (the HA switch `Debug audio stream`): detection off, all audio streamed to `/api/device/stream`
  for 10 min or until switched off. LED cyan. Not tested over `https://`. Format and server side: `../docs/debug-stream.md`.

Serial prints one line per note, event, trigger, server reply and heartbeat. How to run the server:
`.claude/skills/device-debug-server/SKILL.md`.

## Home Assistant (MQTT)

With `mqtt_host` set in `secrets.ini`, `src/ha_mqtt.cpp` connects to the broker (plain TCP, LWT on
`whistle/<node>/status`), registers the node with HA by MQTT discovery and publishes one event per checked
trigger: the server's label, or `rejected`. Without a `debug_server` it sends every ≥3-note trigger as
`trigger`. Heartbeats also go to `whistle/<node>/telemetry` and feed diagnostic sensors. The Identify button
beeps 3 times on the speaker (the mic is off for ~1 s, since they share I2S0 and GPIO33) and holds the LED
white for 5 s. Learn mode (`learn_start` / `learn_stop`, `lib/whistle_cmd` parses the cmds and the server's `learn`
reply; `tools/cmd_test.cpp` is its native test): LED pulses blue, clips upload as learn-session takes (`node` in the
trigger meta) and feedback beeps are replaced by a green or red flash plus `n` ticks (one low beep for a bad take);
see `../docs/mqtt.md`. Protocol: `../docs/mqtt.md`. Give each node its own broker user.

## Pins

| Function        | GPIO | Notes                                         |
|-----------------|------|-----------------------------------------------|
| SK6812 RGB LED  | 27   | `neopixelWrite()`                             |
| Button          | 39   | active low, input only                        |
| PDM mic CLK     | 33   | SPM1423; shared with speaker LRCK             |
| PDM mic DATA    | 23   |                                               |
| Speaker BCLK    | 19   | NS4168 I2S amp                                |
| Speaker DATA    | 22   |                                               |

Mic and speaker share GPIO33, so they can't run at the same time; reconfigure I2S0 to switch.

## Build and flash

```sh
cp secrets.ini.example secrets.ini   # Wi-Fi, OTA password, hostname; gitignored
pio run                              # build only
pio run -e atom-echo -t upload       # first time: USB
pio run -e atom-echo-ota -t upload   # afterwards: Wi-Fi, to <hostname>.local
pio device monitor
```

`atom-echo-public` builds with no secrets at all (empty defaults, OTA password `changeme`), whether or not
`secrets.ini` exists; it is the image CI builds for release. It only works on a board whose NVS is already pinned
(flash any `atom-echo` build once first); a blank board boots into the setup portal. Upload it by OTA with `pio run -e atom-echo-public-ota -t upload` (target and password from `secrets.ini`; add
`--upload-port <ip>` for another board).
Without `secrets.ini`, `atom-echo` builds the same empty defaults.
The partition table (`min_spiffs`, two 1.9 MB app slots) can only change over USB.

### CI releases

Every push to `main` touching `firmware/` builds `atom-echo-public` with `GIT_REV` = the short commit hash, fails if
`firmware.bin` exceeds 90% of the app partition, and publishes GitHub Release `fw-<rev>` with `whistle-<rev>.bin`
and `manifest.json` (`{rev, sha256, size, built_at}`). The binaries are public and contain no secrets. The add-on
caches the newest one and serves it to nodes ([docs/addon.md](../docs/addon.md#firmware-images)).
They are created as pre-releases so HACS does not offer `fw-<rev>` as a version of the integration; the add-on lists
`/releases` and does not care.

Full procedure and troubleshooting: `.claude/skills/flash-board/SKILL.md`.

## OTA

Two paths, which refuse each other while one runs (`ota.h`):

- ArduinoOTA (espota, push from a machine on the LAN): `pio run -e atom-echo-ota -t upload`, or `scripts/flash.sh`.
- HTTP pull, for many nodes (HA's per-node update entity, [docs/ha-integration.md](../docs/ha-integration.md#firmware-updates)):
  the MQTT cmd `ota` (docs/mqtt.md#ota) with URL, SHA-256 and size. The URL is a path resolved against the node's
  server setting, or absolute but only for that same host (the device token goes nowhere else). The node
  (`ota.cpp`) stops the mic, streams the image into the inactive slot hashing as it goes (1 KB buffer, header
  `X-Whistle-Token`), checks size and hash before `Update.end()`, reports progress on `whistle/<node>/ota`
  and reboots. A failed pull leaves the running image alone and resumes detection. LED magenta, as for ArduinoOTA.

Rollback: the arduino-esp32 build has the bootloader's app rollback enabled. `verifyRollbackLater()` stops the core
from validating a new image at boot; `loop()` does it (`ota::mark_healthy`) once Wi-Fi, MQTT (if configured) and the
mic are up. An image that resets before that (crash, Wi-Fi never joins, setup portal) is dropped by the bootloader in
favour of the previous slot, and the node reports `rolled_back` on its `ota` topic. This applies to ArduinoOTA and
HTTP images alike (a USB flash is not on trial).
