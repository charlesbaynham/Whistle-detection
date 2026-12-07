import hashlib
import json

import pytest
from fastapi.testclient import TestClient

from whistle_lab import firmware as fw

IMAGE = b"\xe9" + bytes(range(256)) * 4
API = {"Authorization": "Bearer s3cret"}


def release(rev: str, image: bytes = IMAGE, sha256: str | None = None, tag: str | None = None):
    manifest = dict(rev=rev, sha256=sha256 or hashlib.sha256(image).hexdigest(), size=len(image), built_at="2026-12-04T10:00:00Z")
    files = {f"https://dl/{rev}/manifest.json": json.dumps(manifest).encode(), f"https://dl/{rev}/whistle-{rev}.bin": image}
    meta = dict(tag_name=tag or f"fw-{rev}", draft=False, assets=[dict(name=u.rsplit("/", 1)[1], browser_download_url=u) for u in files])
    return meta, files


@pytest.fixture
def store(tmp_path):
    return fw.FirmwareStore(tmp_path / "firmware")


def test_sync_caches_and_verifies(store):
    meta, files = release("abc1234")
    manifest = store.sync_release([meta], files.__getitem__)
    assert manifest["rev"] == "abc1234" and manifest["size"] == len(IMAGE)
    assert store.latest() == manifest
    assert store.bin_path("abc1234").read_bytes() == IMAGE


def test_bad_sha_rejected_and_nothing_cached(store):
    meta, files = release("abc1234", sha256="0" * 64)
    with pytest.raises(fw.FirmwareError):
        store.sync_release([meta], files.__getitem__)
    assert store.latest() is None and not store.bin_path("abc1234").exists()


def test_cached_release_is_not_downloaded_again_nor_overrides_upload(store):
    meta, files = release("abc1234")
    store.sync_release([meta], files.__getitem__)
    store.add("local1", b"local build")
    assert store.sync_release([meta], files.__getitem__) is None
    assert store.latest()["rev"] == "local1"


def test_non_firmware_and_draft_releases_ignored(store):
    other, files = release("0.5.0", tag="v0.5.0")
    draft, dfiles = release("abc1234")
    draft["draft"] = True
    assert store.sync_release([other, draft], {**files, **dfiles}.__getitem__) is None


def test_prereleases_are_adopted(store):
    meta, files = release("abc1234")
    meta["prerelease"] = True
    assert store.sync_release([meta], files.__getitem__)["rev"] == "abc1234"


def test_keeps_last_three(store):
    for i in range(5):
        store.add(f"r{i}", bytes([i]) * 10)
    assert sorted(p.stem for p in store.root.glob("*.bin")) == ["r2", "r3", "r4"]


def test_poll_tolerates_offline(store):
    def offline(url):
        raise OSError("no route")

    assert store.poll_once(offline) is None and store.latest() is None


def test_poll_once_reads_releases_api(store):
    meta, files = release("abc1234")
    files[fw.RELEASES_URL] = json.dumps([meta]).encode()
    assert store.poll_once(files.__getitem__)["rev"] == "abc1234"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("WHISTLE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("WHISTLE_API_TOKEN", "s3cret")
    monkeypatch.setenv("WHISTLE_DEVICE_TOKEN", "dev")
    from whistle_lab import app as appmod

    monkeypatch.setattr(appmod, "UI_CLIENT", "10.0.0.5")
    return TestClient(appmod.app)


def test_latest_404_until_something_cached(client):
    assert client.get("/api/firmware/latest", headers=API).status_code == 404


def test_upload_becomes_latest_and_device_downloads_it(client):
    r = client.post("/api/firmware", headers=API, data={"rev": "dev1234"}, files={"image": ("fw.bin", IMAGE)})
    assert r.status_code == 201 and r.json()["sha256"] == hashlib.sha256(IMAGE).hexdigest()
    assert client.get("/api/firmware/latest", headers=API).json() == r.json()
    got = client.get("/api/device/firmware/dev1234.bin", headers={"X-Whistle-Token": "dev"})
    assert got.status_code == 200 and got.content == IMAGE


def test_device_download_needs_token(client):
    client.post("/api/firmware", headers=API, data={"rev": "dev1234"}, files={"image": ("fw.bin", IMAGE)})
    assert client.get("/api/device/firmware/dev1234.bin").status_code == 401
    assert client.get("/api/device/firmware/dev1234.bin", headers={"X-Whistle-Token": "nope"}).status_code == 401


def test_device_download_unknown_or_bad_rev(client):
    h = {"X-Whistle-Token": "dev"}
    assert client.get("/api/device/firmware/nope.bin", headers=h).status_code == 404
    assert client.get("/api/device/firmware/.hidden.bin", headers=h).status_code == 400


def test_upload_and_latest_refused_without_api_token(client):
    assert client.post("/api/firmware", data={"rev": "x"}, files={"image": ("f", IMAGE)}).status_code == 403
    assert client.get("/api/firmware/latest").status_code == 403


def test_upload_rejects_bad_rev(client):
    r = client.post("/api/firmware", headers=API, data={"rev": "../x"}, files={"image": ("f", IMAGE)})
    assert r.status_code == 400
