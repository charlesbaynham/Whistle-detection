# Setup portal: hardware test plan

The portal is unverified on hardware. Steps are ordered so a failure at any point is recoverable without USB
(ArduinoOTA runs inside setup mode too, at 192.168.4.1) or, at worst, with the USB cable.

0. Baseline: note the board's `fw` and that its MQTT node is online in HA.
1. **Flash this build over OTA** (`scripts/flash.sh`). NVS is empty, so settings equal `secrets.ini` and behaviour is
   unchanged. Pass: new `fw` in the heartbeat, MQTT online, a whistle still works. Rollback: OTA the previous
   `main`. Nothing below needs the cloud flasher; do it with the board and a phone to hand.
2. **Manual entry**: unplug, hold the button, plug in, keep holding ~2 s (white LED) until the amber breathing LED
   and the beeps. Join `whistle-echo-setup-xxxx` on a phone (password = OTA password); the form should pop up or
   be at `http://192.168.4.1/`. Check the fields show the current values (passwords blank, "(saved)" placeholder).
   Save unchanged: the board reboots, verifies, and returns to normal. Serial: `verify: ... ok`.
3. **Field marking**, one at a time (re-enter setup with the button between): wrong MQTT password (MQTT user/password
   red), wrong MQTT host (host/port red), wrong server port (server red), wrong Wi-Fi password and a non-existent
   SSID (password / SSID red). Each must come back in setup mode within about 30 s with the entered values
   still in the form. Then save the correct values.
4. **Router outage**: power-cycle the board with the router off. After three ~30 s boots it opens the portal;
   switch the router on and within ~5 min of portal idle the board retries and joins by itself.
5. **Idle exit**: open the portal by button and leave it; after 10 min it reboots to normal operation.
6. **Reflash keeps settings**: save a changed `debug_server` in the portal, then OTA flash again; the saved value
   survives, and "Use built-in defaults" returns to `secrets.ini`.

If the board is lost in setup mode: join its AP and OTA-upload (`pio run -e atom-echo-ota -t upload
--upload-port 192.168.4.1`), or flash by USB.
