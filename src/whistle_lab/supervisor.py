"""Add-on start-up helper: ensure the API token exists and announce the add-on to Home Assistant."""

import json
import logging
import os
import secrets
import socket
import urllib.request
from pathlib import Path

DISCOVERY_URL = "http://supervisor/discovery"
PORT = 8000
log = logging.getLogger("whistle_lab.supervisor")


def ensure_token(path: Path) -> str:
    if not path.exists():
        path.write_text(secrets.token_urlsafe(32))
        path.chmod(0o600)
    return path.read_text().strip()


def announce(token: str, supervisor_token: str) -> None:
    body = {"service": "whistle", "config": {"host": socket.gethostname(), "port": PORT, "api_token": token}}
    req = urllib.request.Request(
        DISCOVERY_URL,
        json.dumps(body).encode(),
        {"Authorization": f"Bearer {supervisor_token}", "Content-Type": "application/json"},
    )
    try:
        urllib.request.urlopen(req, timeout=10).close()
    except Exception as e:
        log.warning("discovery POST failed: %s", e)


def main() -> None:
    token = ensure_token(Path(os.environ.get("WHISTLE_TOKEN_FILE", "/data/api_token")))
    if supervisor_token := os.environ.get("SUPERVISOR_TOKEN"):
        announce(token, supervisor_token)
    print(token)


if __name__ == "__main__":
    main()
