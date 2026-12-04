#!/bin/sh
set -e
WHISTLE_DEVICE_TOKEN="$(python -c 'import json; print(json.load(open("/data/options.json")).get("device_token", ""))')"
export WHISTLE_DEVICE_TOKEN
exec whistle-lab
