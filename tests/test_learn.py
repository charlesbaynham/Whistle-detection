import pytest
from fastapi.testclient import TestClient

from test_api import DOWN, UP, tune_wav
from whistle_lab import learn


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("WHISTLE_DATA_DIR", str(tmp_path))
    from whistle_lab import app as appmod

    monkeypatch.setattr(appmod, "learn_sessions", learn.Sessions())
    now = [0.0]
    monkeypatch.setattr(learn, "clock", lambda: now[0])
    c = TestClient(appmod.app)
    c.now = now
    return c


def trigger(client, wav, node="n1"):
    r = client.post("/api/device/trigger", files={"audio": ("t.wav", wav)}, data={"meta": f'{{"node": "{node}"}}'})
    assert r.status_code == 200, r.text
    return r.json()


def whistle_take(i, freqs=UP):
    return tune_wav([f * (1 + 0.02 * i) for f in freqs], seed=i)


def start(client, label="new", node="n1", **kw):
    r = client.post("/api/learn", json={"label": label, "node": node, **kw})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def takes(client, sid, freqs=UP, n=3, node="n1"):
    return [trigger(client, whistle_take(i, freqs), node)["learn"] for i in range(n)]


def status(client, sid):
    return client.get(f"/api/learn/{sid}").json()


def add_library(client, label, freqs):
    for i in range(2):
        client.post("/api/recordings", files={"audio": ("a.wav", whistle_take(i + 5, freqs))},
                    data={"dataset": "default", "label": label})


def staged(tmp_path):
    return list((tmp_path / learn.STAGING).glob("*")) if (tmp_path / learn.STAGING).is_dir() else []


def test_lifecycle_and_accept(client, tmp_path):
    sid = start(client)
    assert status(client, sid) == {"id": sid, "state": "waiting", "label": "new", "node": "n1", "n_takes": 3, "takes": []}
    reports = takes(client, sid, n=2)
    assert [r["n"] for r in reports] == [1, 2] and all(r["ok"] and r["session"] == sid for r in reports)
    assert status(client, sid)["state"] == "waiting"
    assert takes(client, sid, n=1)[0]["n"] == 3

    s = status(client, sid)
    assert s["state"] == "done" and len(s["takes"]) == 3 and all(t["ok"] for t in s["takes"])
    checks = s["checks"]
    assert checks["ok"] and checks["agree"]["ok"] and len(checks["agree"]["per_take"]) == 3
    assert checks["too_close"] == [] and checks["false_alarms"] == dict(n=0, clips=0, hours=0.0, per_hour=0.0)
    assert client.get("/api/recordings?dataset=device-triggers").json() == []

    r = client.post(f"/api/learn/{sid}/accept")
    assert r.status_code == 200 and r.json() == {"label": "new", "slug": "new", "n_recordings": 3}
    assert [t["label"] for t in client.get("/api/templates").json()] == ["new"]
    assert {m["id"] for m in client.get("/api/recordings?dataset=default").json()} == {t["id"] for t in s["takes"]}
    assert staged(tmp_path) == [] and status(client, sid)["state"] == "accepted"
    assert client.post(f"/api/learn/{sid}/accept").status_code == 409


def test_take_reply_never_reaches_ha(client):
    start(client)
    reply = trigger(client, whistle_take(0))
    assert reply["detected"] is False and "label" not in reply and set(reply["learn"]) == {"session", "n", "ok"}


def test_unusable_take_is_reported_and_not_counted(client):
    sid = start(client)
    reply = trigger(client, tune_wav([], seed=1))["learn"]
    assert reply == {"session": sid, "n": 0, "ok": False}
    (take,) = status(client, sid)["takes"]
    assert not take["ok"] and "notes" in take["reason"]
    takes(client, sid, n=3)
    s = status(client, sid)
    assert s["state"] == "done" and len(s["takes"]) == 4
    assert client.post(f"/api/learn/{sid}/accept").json()["n_recordings"] == 3


def test_other_nodes_are_unaffected(client):
    sid = start(client)
    assert trigger(client, whistle_take(0), node="n2")["checked"] is False
    assert status(client, sid)["takes"] == []
    assert trigger(client, whistle_take(0))["learn"]["session"] == sid


def test_takes_that_disagree_fail_agreement(client):
    sid = start(client)
    for i, f in enumerate([UP, UP, DOWN]):
        trigger(client, whistle_take(i, f))
    checks = status(client, sid)["checks"]
    assert not checks["ok"] and not checks["agree"]["ok"]
    assert [t["detected"] for t in checks["agree"]["per_take"]] == [False, False, False]
    assert client.post(f"/api/learn/{sid}/accept").status_code == 409
    assert client.post(f"/api/learn/{sid}/accept", json={"force": True}).status_code == 200


def test_too_close_to_existing_pattern(client):
    add_library(client, "up", UP)
    sid = start(client, "also up")
    takes(client, sid)
    checks = status(client, sid)["checks"]
    assert checks["agree"]["ok"] and checks["too_close"] == ["up"] and not checks["ok"]


def test_distinct_from_existing_pattern(client):
    add_library(client, "up", UP)
    sid = start(client, "down")
    takes(client, sid, DOWN)
    checks = status(client, sid)["checks"]
    assert checks["too_close"] == [] and checks["ok"]


def test_false_alarms_over_rejected_clips(client):
    trigger(client, whistle_take(7), node="elsewhere")           # no templates yet: stored, rejected
    trigger(client, tune_wav([], seed=8), node="elsewhere")       # silence
    sid = start(client)
    takes(client, sid)
    fa = status(client, sid)["checks"]["false_alarms"]
    assert fa["n"] == 1 and fa["clips"] == 2 and fa["per_hour"] == pytest.approx(3600 / (1.85 + 0.80), rel=0.01)
    assert not status(client, sid)["checks"]["ok"]
    assert client.post(f"/api/learn/{sid}/accept").status_code == 409
    assert client.post(f"/api/learn/{sid}/accept", json={"force": True}).json()["n_recordings"] == 3


def test_negative_dataset_is_replayed(client):
    client.post("/api/recordings", files={"audio": ("a.wav", whistle_take(9))}, data={"dataset": "tv-night", "label": ""})
    client.post("/api/recordings", files={"audio": ("a.wav", whistle_take(9))}, data={"dataset": "other", "label": ""})
    sid = start(client)
    takes(client, sid)
    assert status(client, sid)["checks"]["false_alarms"]["clips"] == 1


def test_cancel_discards_takes(client, tmp_path):
    sid = start(client)
    takes(client, sid, n=2)
    assert len(staged(tmp_path)) == 4
    assert client.delete(f"/api/learn/{sid}").json()["state"] == "cancelled"
    assert staged(tmp_path) == []
    assert trigger(client, whistle_take(0))["checked"] is False   # an ordinary trigger again
    start(client)                                                  # the node is free
    assert client.get("/api/templates?dataset=default").status_code == 404


def test_expiry(client, tmp_path):
    sid = start(client, timeout_s=30)
    takes(client, sid, n=2)
    client.now[0] = 31
    assert status(client, sid)["state"] == "expired" and staged(tmp_path) == []
    assert trigger(client, whistle_take(0))["checked"] is False
    assert client.post(f"/api/learn/{sid}/accept").status_code == 409


def test_finished_session_expires_unaccepted(client, tmp_path):
    sid = start(client)
    takes(client, sid)
    client.now[0] = learn.DONE_TTL_S - 1
    assert status(client, sid)["state"] == "done"
    client.now[0] = learn.DONE_TTL_S + 100
    assert status(client, sid)["state"] == "expired" and staged(tmp_path) == []
    client.now[0] = learn.DONE_TTL_S + 100 + learn.RETAIN_S + 1
    assert client.get(f"/api/learn/{sid}").status_code == 404


def test_conflicts_and_validation(client):
    sid = start(client)
    assert client.post("/api/learn", json={"label": "other", "node": "n1"}).status_code == 409
    start(client, "other", node="n2")
    add_library(client, "Up Down!", UP)
    assert client.post("/api/learn", json={"label": "up down?", "node": "n3"}).status_code == 409  # same slug
    assert client.post("/api/learn", json={"label": "Up Down!", "node": "n3"}).status_code == 409
    assert client.post("/api/learn", json={"label": " ", "node": "n3"}).status_code == 400
    assert client.post("/api/learn", json={"label": "x", "node": "n3", "takes": 1}).status_code == 422
    assert client.get("/api/learn/nope").status_code == 404
    assert client.delete("/api/learn/nope").status_code == 404
    assert client.post(f"/api/learn/{sid}/accept").status_code == 409   # still waiting
    client.delete(f"/api/learn/{sid}")
    start(client, "again")                                              # ended sessions don't block the node
