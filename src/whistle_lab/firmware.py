"""Firmware images for the nodes: cached from the newest `fw-<rev>` GitHub Release, or uploaded by hand.

    $WHISTLE_DATA_DIR/firmware/<rev>.bin
    $WHISTLE_DATA_DIR/firmware/latest.json   # {rev, sha256, size, built_at}
"""

import asyncio
import hashlib
import json
import os
import re
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

REPO = os.environ.get("WHISTLE_FIRMWARE_REPO", "charlesbaynham/Whistle-detection")
RELEASES_URL = os.environ.get("WHISTLE_FIRMWARE_RELEASES_URL", f"https://api.github.com/repos/{REPO}/releases?per_page=30")
POLL_S = 600
KEEP = 3
TAG_PREFIX = "fw-"
REV_RE = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")


class FirmwareError(Exception):
    pass


def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "whistle-lab", "Accept": "application/octet-stream, application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


class FirmwareStore:
    def __init__(self, root: Path):
        self.root = root

    def bin_path(self, rev: str) -> Path:
        if not REV_RE.match(rev) or rev.startswith("."):
            raise FirmwareError(f"invalid rev {rev!r}")
        return self.root / f"{rev}.bin"

    def latest(self) -> dict | None:
        try:
            return json.loads((self.root / "latest.json").read_text())
        except (OSError, ValueError):
            return None

    def add(self, rev: str, data: bytes, sha256: str | None = None, built_at: str | None = None) -> dict:
        digest = hashlib.sha256(data).hexdigest()
        if sha256 is not None and digest != sha256.lower():
            raise FirmwareError(f"sha256 mismatch for {rev}: got {digest}, expected {sha256}")
        path = self.bin_path(rev)
        self.root.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        manifest = dict(rev=rev, sha256=digest, size=len(data), built_at=built_at or datetime.now(timezone.utc).isoformat())
        (self.root / "latest.json").write_text(json.dumps(manifest))
        for old in sorted(self.root.glob("*.bin"), key=lambda p: p.stat().st_mtime, reverse=True)[KEEP:]:
            old.unlink()
        return manifest

    def sync_release(self, releases: list[dict], download=fetch) -> dict | None:
        """Adopt the newest fw release unless its image is already cached. Returns the new manifest, else None."""
        release = next((r for r in releases if r["tag_name"].startswith(TAG_PREFIX) and not r.get("draft")), None)
        if release is None:
            return None
        urls = {a["name"]: a["browser_download_url"] for a in release["assets"]}
        manifest = json.loads(download(urls["manifest.json"]))
        if self.bin_path(manifest["rev"]).exists():
            return None
        return self.add(manifest["rev"], download(urls[f"whistle-{manifest['rev']}.bin"]), manifest["sha256"], manifest["built_at"])

    def poll_once(self, get=fetch) -> dict | None:
        try:
            return self.sync_release(json.loads(get(RELEASES_URL)), get)
        except (OSError, ValueError, KeyError, FirmwareError) as e:
            print(f"[firmware] poll failed: {e!r}", flush=True)
            return None


async def poll_forever(store: FirmwareStore):
    while True:
        if new := await asyncio.to_thread(store.poll_once):
            print(f"[firmware] cached {new['rev']}", flush=True)
        await asyncio.sleep(POLL_S)
