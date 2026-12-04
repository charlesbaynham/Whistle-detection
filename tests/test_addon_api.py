import json
from unittest import mock

import pytest
from fastapi.testclient import TestClient

from test_api import wav_bytes
from whistle_lab import supervisor

UI = "10.0.0.5"


@pytest.fixture
def locked(tmp_path, monkeypatch):
    monkeypatch.setenv("WHISTLE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("WHISTLE_API_TOKEN", "s3cret")
    from whistle_lab import app as appmod

    monkeypatch.setattr(appmod, "UI_CLIENT", UI)
    return TestClient(appmod.app)  # TestClient's peer is "testclient", not UI


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_token_accepted(locked):
    assert locked.get("/api/datasets", headers=bearer("s3cret")).status_code == 200


@pytest.mark.parametrize("headers", [{}, bearer("wrong"), {"Authorization": "s3cret"}, {"Authorization": "Basic s3cret"}])
def test_wrong_or_missing_token_refused(locked, headers):
    assert locked.get("/api/datasets", headers=headers).status_code == 403


def test_token_does_not_open_the_ui(locked):
    assert locked.get("/", headers=bearer("s3cret")).status_code == 403


def test_no_token_configured_never_matches(locked, monkeypatch):
    monkeypatch.delenv("WHISTLE_API_TOKEN")
    assert locked.get("/api/datasets", headers=bearer("")).status_code == 403


def test_status(locked):
    h = bearer("s3cret")
    empty = locked.get("/api/status", headers=h).json()
    assert empty["n_patterns"] == 0 and empty["version"]
    for _ in range(2):
        locked.post("/api/recordings", headers=h, files={"audio": ("a.wav", wav_bytes())},
                    data={"dataset": "default", "label": "tone"})
    again = locked.get("/api/status", headers=h).json()
    assert again["patterns_etag"] == locked.get("/api/status", headers=h).json()["patterns_etag"]
    assert set(again) == {"version", "patterns_etag", "n_patterns"}


def test_ensure_token_is_stable(tmp_path):
    path = tmp_path / "api_token"
    first = supervisor.ensure_token(path)
    assert len(first) >= 32 and supervisor.ensure_token(path) == first


def test_announce_posts_discovery():
    with mock.patch("urllib.request.urlopen") as urlopen, mock.patch("socket.gethostname", return_value="addon-host"):
        supervisor.announce("tok", "sup")
    req = urlopen.call_args.args[0]
    assert req.full_url == "http://supervisor/discovery"
    assert req.get_header("Authorization") == "Bearer sup"
    assert json.loads(req.data) == {"service": "whistle",
                                    "config": {"host": "addon-host", "port": 8000, "api_token": "tok"}}


def test_announce_failure_is_not_fatal():
    with mock.patch("urllib.request.urlopen", side_effect=OSError("down")):
        supervisor.announce("tok", "sup")


def test_main_exports_token_and_announces(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("WHISTLE_TOKEN_FILE", str(tmp_path / "t"))
    monkeypatch.setenv("SUPERVISOR_TOKEN", "sup")
    with mock.patch.object(supervisor, "announce") as announce:
        supervisor.main()
    token = capsys.readouterr().out.strip()
    announce.assert_called_once_with(token, "sup")
