#!/usr/bin/env bash
# Build and OTA-flash the board from this checkout. Run on the flasher (CT 138) by its push-webhook
# listener, from a fresh clone of the pushed commit: cd <clone> && BEFORE_SHA=<sha before the push> scripts/ci-flash.sh
# Skips (exit 0) unless firmware/ differs from what was last flashed here, or from BEFORE_SHA if nothing was flashed yet.
# FORCE=1 flashes regardless. Needs /etc/flasher/secrets.ini. Exit: 0 flashed or skipped | 1 failed.
set -euo pipefail
cd "$(dirname "$0")/.."

SECRETS=${FLASHER_SECRETS:-/etc/flasher/secrets.ini}
BOARD_IP=${BOARD_IP:-10.0.1.52}
STATE=${FLASHER_STATE:-/var/lib/flasher/last-firmware-tree}
LOCK=/run/lock/flasher-ota.lock   # shared with scripts/flash.sh runs
export PATH=/root/.local/bin:$PATH PLATFORMIO_BUILD_CACHE_DIR=${PLATFORMIO_BUILD_CACHE_DIR:-/root/.cache/pio-build}

REV=$(git rev-parse --short=7 HEAD)
TREE=$(git rev-parse HEAD:firmware)   # everything the build reads is under firmware/

if [ -z "${FORCE:-}" ]; then
  if [ -s "$STATE" ]; then BASE=$(cat "$STATE")
  elif [ -n "${BEFORE_SHA:-}" ] && BASE=$(git rev-parse -q --verify "$BEFORE_SHA:firmware" 2>/dev/null); then :
  else BASE=; fi
  if [ "$BASE" = "$TREE" ]; then echo "firmware unchanged at $REV (tree ${TREE:0:7}): not flashing"; exit 0; fi
fi
[ -s "$SECRETS" ] || { echo "FLASH FAIL: $SECRETS missing (bin/seed-flasher-secret.sh in homelab-infra)" >&2; exit 1; }

cp "$SECRETS" firmware/secrets.ini
trap 'rm -f firmware/secrets.ini' EXIT
cd firmware
export GIT_REV=$REV
echo "flashing $REV to $BOARD_IP"
exec 9>"$LOCK"; flock 9
for try in 1 2; do   # one-off failures succeed on retry; the board's Wi-Fi power-save makes probes lossy
  pio run -e atom-echo-ota -t upload --upload-port "$BOARD_IP" && break
  [ $try = 2 ] && { echo "FLASH FAIL: upload failed twice" >&2; exit 1; }
  sleep 5
done
mkdir -p "$(dirname "$STATE")"; echo "$TREE" > "$STATE"
echo "FLASH OK rev=$REV"
