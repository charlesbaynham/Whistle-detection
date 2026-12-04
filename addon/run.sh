#!/bin/sh
set -e
WHISTLE_DEVICE_TOKEN="$(python -c 'import json; print(json.load(open("/data/options.json")).get("device_token", ""))')"
WHISTLE_API_TOKEN="$(python -m whistle_lab.supervisor)"
export WHISTLE_DEVICE_TOKEN WHISTLE_API_TOKEN
exec whistle-lab
