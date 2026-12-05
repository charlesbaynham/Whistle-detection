"""Whistle-lab server: serves the recorder UI and stores labelled WAV recordings.

Storage layout (plain files, easy to glob from numpy/scipy later):

    $WHISTLE_DATA_DIR/<dataset>/<id>.wav
    $WHISTLE_DATA_DIR/<dataset>/<id>.json   # label, notes, sample rate, timestamps, ...
"""

import asyncio
import contextlib
import io
import json
import os
import re
import subprocess
import uuid
import wave
from datetime import datetime, timezone
from pathlib import Path

import hashlib
import hmac

from fastapi import BackgroundTasks, Body, Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
import numpy as np
from scipy.io import wavfile

from pydantic import BaseModel, Field

from . import detect as det
from . import learn
from . import firmware as fw
from .stream import MAX_STREAM_S, SAMPLE_RATE, StreamRecorder

STATIC = Path(__file__).parent / "static"
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def data_dir() -> Path:
    d = Path(os.environ.get("WHISTLE_DATA_DIR", "data")).resolve()
    d.mkdir(parents=True, exist_ok=True)
    return d


def _check_name(name: str, what: str) -> str:
    if not NAME_RE.match(name) or name.startswith("."):
        raise HTTPException(400, f"invalid {what}: use letters, digits, _ . - only")
    return name


def _paths(dataset: str, rec_id: str) -> tuple[Path, Path]:
    d = data_dir() / _check_name(dataset, "dataset")
    _check_name(rec_id, "id")
    return d / f"{rec_id}.wav", d / f"{rec_id}.json"


def _version() -> str:
    """Short commit hash: baked into the image as WHISTLE_VERSION, else read from git, else 'dev'."""
    if v := os.environ.get("WHISTLE_VERSION"):
        return v[:7]
    try:
        r = subprocess.run(["git", "rev-parse", "--short=7", "HEAD"], cwd=STATIC, capture_output=True, text=True)
        return r.stdout.strip() or "dev" if r.returncode == 0 else "dev"
    except OSError:
        return "dev"


VERSION = _version()

def firmware_store() -> fw.FirmwareStore:
    return fw.FirmwareStore(data_dir() / "firmware")


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI):
    poller = asyncio.create_task(fw.poll_forever(firmware_store())) if fw.REPO else None
    yield
    if poller:
        poller.cancel()


app = FastAPI(title="whistle-lab", lifespan=lifespan)

UI_CLIENT = os.environ.get("WHISTLE_UI_CLIENT", "")
LAN_PATHS = ("/api/device/", "/health")


def _has_api_token(request: Request) -> bool:
    expected = os.environ.get("WHISTLE_API_TOKEN", "")
    scheme, _, given = request.headers.get("authorization", "").partition(" ")
    return bool(expected) and scheme.lower() == "bearer" and hmac.compare_digest(given.encode(), expected.encode())


@app.middleware("http")
async def lan_port_serves_devices_only(request: Request, call_next):
    """In the HA add-on the UI is reached only through Ingress (HA-authenticated, from WHISTLE_UI_CLIENT); the
    same port is open on the LAN for the nodes, so everything else is refused from any other address."""
    client = request.client.host if request.client else ""
    api_ok = request.url.path.startswith("/api/") and _has_api_token(request)
    if UI_CLIENT and client != UI_CLIENT and not api_ok and not request.url.path.startswith(LAN_PATHS):
        return PlainTextResponse("whistle-lab UI is only served through Home Assistant", status_code=403)
    return await call_next(request)


@app.get("/api/version")
def version():
    return {"version": VERSION}


@app.get("/api/status")
def status():
    try:
        tpls = _templates("default")
    except HTTPException:
        tpls = {}
    digest = hashlib.sha256()
    for label, t in sorted(tpls.items()):
        digest.update(label.encode())
        for key in ("steps", "durations", "onsets"):
            digest.update(t[key].round(3).tobytes())
        digest.update(f"{t['f0_hz']:.1f}{t['n_examples']}".encode())
    return {"version": VERSION, "patterns_etag": digest.hexdigest()[:16], "n_patterns": len(tpls)}


@app.get("/health")
def health():
    data_dir()
    return {"status": "ok"}


@app.get("/api/datasets")
def list_datasets():
    return sorted(p.name for p in data_dir().iterdir() if p.is_dir())


@app.get("/api/recordings")
def list_recordings(dataset: str | None = None):
    dirs = [data_dir() / _check_name(dataset, "dataset")] if dataset else [
        p for p in data_dir().iterdir() if p.is_dir()
    ]
    out = []
    for d in dirs:
        for meta in d.glob("*.json"):
            out.append(json.loads(meta.read_text()))
    return sorted(out, key=lambda m: m["created"], reverse=True)


@app.post("/api/recordings", status_code=201)
async def upload(
    audio: UploadFile = File(...),
    dataset: str = Form(...),
    label: str = Form(""),
    notes: str = Form(""),
    client: str = Form("{}"),
):
    _check_name(dataset, "dataset")
    rec_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "_" + uuid.uuid4().hex[:6]
    wav_path, meta_path = _paths(dataset, rec_id)
    wav_path.parent.mkdir(parents=True, exist_ok=True)

    raw = await audio.read()
    wav_path.write_bytes(raw)
    try:
        with wave.open(str(wav_path)) as w:
            sr, n, ch, sw = w.getframerate(), w.getnframes(), w.getnchannels(), w.getsampwidth()
    except (wave.Error, EOFError) as e:
        wav_path.unlink(missing_ok=True)
        raise HTTPException(400, f"not a valid WAV: {e}")

    meta = {
        "id": rec_id,
        "dataset": dataset,
        "label": label.strip(),
        "notes": notes.strip(),
        "sample_rate": sr,
        "n_samples": n,
        "channels": ch,
        "sample_width_bytes": sw,
        "duration_s": n / sr,
        "created": datetime.now(timezone.utc).isoformat(),
        "client": json.loads(client or "{}"),  # user agent, getUserMedia track settings
    }
    meta_path.write_text(json.dumps(meta, indent=2))
    return meta


@app.get("/api/recordings/{dataset}/{rec_id}.wav")
def get_audio(dataset: str, rec_id: str):
    wav_path, _ = _paths(dataset, rec_id)
    if not wav_path.exists():
        raise HTTPException(404)
    return FileResponse(wav_path, media_type="audio/wav")


@app.patch("/api/recordings/{dataset}/{rec_id}")
def update(dataset: str, rec_id: str, body: dict):
    _, meta_path = _paths(dataset, rec_id)
    if not meta_path.exists():
        raise HTTPException(404)
    meta = json.loads(meta_path.read_text())
    for k in ("label", "notes"):
        if k in body:
            meta[k] = str(body[k]).strip()
    meta_path.write_text(json.dumps(meta, indent=2))
    return meta


@app.delete("/api/recordings/{dataset}/{rec_id}", status_code=204)
def delete(dataset: str, rec_id: str):
    wav_path, meta_path = _paths(dataset, rec_id)
    if not meta_path.exists():
        raise HTTPException(404)
    wav_path.unlink(missing_ok=True)
    meta_path.unlink()


MAX_DETECT_S = 60


def _templates(dataset: str):
    d = data_dir() / _check_name(dataset, "dataset")
    if not d.is_dir():
        raise HTTPException(404, f"no dataset {dataset}")
    return det.templates(d)


def _template_info(label: str, t: dict) -> dict:
    return dict(label=label, steps=t["steps"].round(2).tolist(), durations=t["durations"].round(3).tolist(),
                onsets=t["onsets"].round(3).tolist(), f0_hz=round(t["f0_hz"], 1), n_examples=t["n_examples"])


@app.get("/api/templates")
def get_templates(dataset: str = "default"):
    return [_template_info(k, v) for k, v in _templates(dataset).items()]


MAX_SLUG_LEN = 32  # firmware MAX_TYPE_LEN


def slug_of(label: str) -> str:
    """The event type the firmware derives from a label (`sanitize` in ha_mqtt.cpp)."""
    slug = re.sub(rb"[^a-z0-9]", b"_", label.encode().lower())[:MAX_SLUG_LEN]  # the firmware works on bytes
    return slug.decode() or "unlabelled"


def _label_metas(dataset: str, label: str) -> list[Path]:
    d = data_dir() / _check_name(dataset, "dataset")
    return [p for p in sorted(d.glob("*.json")) if json.loads(p.read_text()).get("label") == label]


@app.get("/api/patterns")
def get_patterns(dataset: str = "default"):
    return [dict(_template_info(k, v), slug=slug_of(k), n_recordings=len(_label_metas(dataset, k)))
            for k, v in sorted(_templates(dataset).items())]


@app.patch("/api/labels/{dataset}/{label:path}")
def relabel(dataset: str, label: str, body: dict):
    new = str(body.get("label", "")).strip()
    if not new:
        raise HTTPException(400, "label must not be empty")
    metas = _label_metas(dataset, label)
    if not metas:
        raise HTTPException(404, f"no recordings labelled {label!r} in {dataset}")
    if _label_metas(dataset, new):
        raise HTTPException(409, f"label {new!r} already exists in {dataset}")
    for p in metas:
        p.write_text(json.dumps({**json.loads(p.read_text()), "label": new}, indent=2))
    return {"label": new, "slug": slug_of(new), "n_recordings": len(metas)}


TRASH_DATASET = "trash"


@app.delete("/api/labels/{dataset}/{label:path}")
def delete_label(dataset: str, label: str):
    """Never erases: the recordings move to the `trash` dataset, remembering where they came from."""
    if dataset == TRASH_DATASET:
        raise HTTPException(400, "already in trash")
    metas = _label_metas(dataset, label)
    if not metas:
        raise HTTPException(404, f"no recordings labelled {label!r} in {dataset}")
    trash = data_dir() / TRASH_DATASET
    trash.mkdir(exist_ok=True)
    deleted_at = datetime.now(timezone.utc).isoformat()
    for p in metas:
        meta = {**json.loads(p.read_text()), "deleted_label": label, "deleted_from": dataset, "deleted_at": deleted_at}
        (trash / p.name).write_text(json.dumps(meta, indent=2))
        p.with_suffix(".wav").replace(trash / p.with_suffix(".wav").name)
        p.unlink()
    return {"moved": len(metas)}


@app.post("/api/detect")
async def detect(audio: UploadFile = File(...), dataset: str = Form("default")):
    tpls = _templates(dataset)
    if not tpls:
        raise HTTPException(409, f"dataset {dataset} has no patterns yet (need >=2 clean examples per label)")
    try:
        sr, x = wavfile.read(io.BytesIO(await audio.read()))
    except ValueError as e:
        raise HTTPException(400, f"not a valid WAV: {e}")
    if x.ndim > 1:
        x = x.mean(axis=1)
    if x.dtype.kind == "i":
        x = x / float(-np.iinfo(x.dtype).min)
    if not 0.2 < len(x) / sr <= MAX_DETECT_S:
        raise HTTPException(400, f"clip must be 0.2–{MAX_DETECT_S} s")
    return det.detect(x, sr, tpls)


DEVICE_DATASET = "device-triggers"


def require_device_token(x_whistle_token: str = Header("")):
    """If WHISTLE_DEVICE_TOKEN is set, the device endpoints need it as X-Whistle-Token. Unset = open."""
    want = os.environ.get("WHISTLE_DEVICE_TOKEN", "")
    if want and not hmac.compare_digest(x_whistle_token.encode(), want.encode()):
        raise HTTPException(401, "bad or missing X-Whistle-Token")


@app.post("/api/device/trigger", dependencies=[Depends(require_device_token)])
async def device_trigger(background: BackgroundTasks, audio: UploadFile = File(...), meta: str = Form("{}"),
                         dataset: str = Form("default")):
    """A clip the device's trigger forwarded: saved to DEVICE_DATASET with the device's debug metadata, then
    re-checked by the full detector against `dataset`'s templates. The reply is short for the device to parse.
    While a learn session waits for takes from this node, the clip is a take instead (see `_learn_take`)."""
    m = json.loads(meta or "{}")
    if session := learn_sessions.collecting_for(str(m.get("node")), str(m.get("host"))):
        return await _learn_take(session, audio, m, background)
    saved = await upload(audio=audio, dataset=DEVICE_DATASET, label="", notes="", client=json.dumps(m))
    sr, x = wavfile.read(data_dir() / DEVICE_DATASET / f"{saved['id']}.wav")
    x = x / 32768.0 if x.dtype.kind == "i" else x
    tpls = _templates(dataset) if (data_dir() / dataset).is_dir() else {}
    res = det.detect(x, sr, tpls) if tpls and len(x) / sr > 0.2 else None
    best = res["candidates"][0] if res and res["candidates"] else None
    reply = dict(id=saved["id"], detected=bool(res and res["detected"]), label=res and res["label"],
                 rho=best and best["rho"], veto=best and best["veto"], checked=res is not None)
    saved["server"] = dict(reply, best_label=best and best["label"], threshold=res and res["threshold"])
    (data_dir() / DEVICE_DATASET / f"{saved['id']}.json").write_text(json.dumps(saved, indent=2))
    hz = [round(n[2]) for n in m.get("notes", [])]
    print(f"[trigger] {m.get('host', '?')} {saved['duration_s']:.2f}s notes={hz} -> "
          f"{'DETECTED ' + reply['label'] if reply['detected'] else 'rejected'} "
          f"best={saved['server']['best_label']} rho={reply['rho'] and round(reply['rho'])} veto={reply['veto']} "
          f"id={saved['id']}", flush=True)
    return reply


learn_sessions = learn.Sessions()
NEGATIVE_DATASET_RE = re.compile(r"(^|[-_.])(neg|negative|tv)", re.IGNORECASE)


def _default_templates() -> dict:
    return det.templates(data_dir() / "default") if (data_dir() / "default").is_dir() else {}


def _negative_clips() -> list[Path]:
    """Audio known not to contain a new pattern: device clips the server rejected, and datasets named like
    negatives or TV recordings."""
    clips = []
    for d in sorted(p for p in data_dir().iterdir() if p.is_dir()):
        for meta in sorted(d.glob("*.json")):
            if d.name == DEVICE_DATASET:
                if json.loads(meta.read_text()).get("server", {}).get("detected", True):
                    continue
            elif not NEGATIVE_DATASET_RE.search(d.name):
                continue
            clips.append(meta.with_suffix(".wav"))
    return clips


async def _learn_take(session: learn.Session, audio: UploadFile, m: dict, background: BackgroundTasks):
    saved = await upload(audio=audio, dataset=learn.STAGING, label=session.label, notes="",
                         client=json.dumps({**m, "learn_session": session.id}))
    take = learn.Take(saved["id"], ok=False)
    take.reason = await asyncio.to_thread(learn.assess_take, session.wav(take))
    take.ok = take.reason is None and session.state == "waiting"  # the session may have ended while we assessed
    if session.state == "waiting":
        session.takes.append(take)
    else:
        for suffix in (".wav", ".json"):
            session.wav(take).with_suffix(suffix).unlink(missing_ok=True)
    if len(session.good) >= session.n_takes and session.state == "waiting":
        session.state = "checking"
        background.add_task(_learn_check, session)
    return dict(detected=False, learn=dict(session=session.id, n=len(session.good), ok=take.ok))


async def _learn_check(session: learn.Session):
    clips = [learn.at_16k(session.wav(t)) for t in session.good]
    try:
        checks = await asyncio.to_thread(learn.run_checks, clips, _default_templates(), _negative_clips())
    except Exception as e:
        checks = dict(ok=False, error=repr(e))
    if session.state == "checking":
        session.state, session.checks = "done", checks
        session.deadline = learn.clock() + learn.DONE_TTL_S


class LearnRequest(BaseModel):
    label: str = Field(min_length=1, max_length=64)
    node: str = Field(min_length=1)
    takes: int = Field(3, ge=2, le=10)
    timeout_s: float = Field(90, ge=5, le=900)


def _session(sid: str) -> learn.Session:
    if not (s := learn_sessions.get(sid)):
        raise HTTPException(404, f"no learn session {sid}")
    return s


@app.post("/api/learn")
def learn_start(req: LearnRequest):
    label = req.label.strip()
    if not label:
        raise HTTPException(400, "label must not be empty")
    if learn_sessions.live_for(req.node):
        raise HTTPException(409, f"a learn session is already active for node {req.node}")
    if any(slug_of(json.loads(p.read_text())["label"]) == slug_of(label)
           for p in (data_dir() / "default").glob("*.json")):
        raise HTTPException(409, f"label {label!r} already exists in default")
    return {"id": learn_sessions.start(label, req.node, req.takes, req.timeout_s, data_dir() / learn.STAGING).id}


@app.get("/api/learn/{sid}")
def learn_status(sid: str):
    return _session(sid).view()


@app.post("/api/learn/{sid}/accept")
def learn_accept(sid: str, body: dict = Body({})):
    s = _session(sid)
    if s.state != "done":
        raise HTTPException(409, f"session is {s.state}, not done")
    if not (s.checks["ok"] or body.get("force")):
        raise HTTPException(409, "checks failed; pass {\"force\": true} to accept anyway")
    if _label_metas("default", s.label):
        raise HTTPException(409, f"label {s.label!r} already exists in default")
    learn.move_takes(s, data_dir() / "default")
    s.end("accepted")
    return {"label": s.label, "slug": slug_of(s.label), "n_recordings": len(s.good)}


@app.delete("/api/learn/{sid}")
def learn_cancel(sid: str):
    s = _session(sid)
    if s.state in ("waiting", "checking", "done"):
        s.discard_takes()
        s.end("cancelled")
    return s.view()


MAX_PLAYBACK_PATTERNS, MAX_PLAYBACK_NOTES = 12, 10


@app.get("/api/device/patterns", dependencies=[Depends(require_device_token)], response_class=PlainTextResponse)
def device_patterns(dataset: str = "default"):
    """The registered patterns as the device plays them back on a button press: one line per pattern,
    `label hz:dur_ms:onset_ms hz:dur_ms:onset_ms ...`, onsets relative to the first note. Plain text so the
    firmware needs no JSON parser."""
    lines = []
    for label, t in sorted(_templates(dataset).items())[:MAX_PLAYBACK_PATTERNS]:
        hz = t["f0_hz"] * 2.0 ** (np.concatenate([[0.0], np.cumsum(t["steps"])]) / 12)
        notes = zip(hz, t["durations"], t["onsets"])
        lines.append(" ".join([label.replace(" ", "_")] + [
            f"{round(f)}:{round(d * 1000)}:{round(o * 1000)}" for f, d, o in list(notes)[:MAX_PLAYBACK_NOTES]]))
    return "\n".join(lines) + "\n"


@app.post("/api/device/heartbeat", dependencies=[Depends(require_device_token)])
def device_heartbeat(body: dict):
    body["received"] = datetime.now(timezone.utc).isoformat()
    with open(data_dir() / "device-heartbeats.jsonl", "a") as f:
        f.write(json.dumps(body) + "\n")
    print("[heartbeat] " + " ".join(f"{k}={v}" for k, v in body.items() if k != "received"), flush=True)
    return {"ok": True}


@app.get("/api/device/firmware/{rev}.bin", dependencies=[Depends(require_device_token)])
def device_firmware(rev: str):
    try:
        path = firmware_store().bin_path(rev)
    except fw.FirmwareError as e:
        raise HTTPException(400, str(e))
    if not path.exists():
        raise HTTPException(404)
    return FileResponse(path, media_type="application/octet-stream")


@app.get("/api/firmware/latest")
def firmware_latest():
    if (latest := firmware_store().latest()) is None:
        raise HTTPException(404, "no firmware cached yet")
    return latest


@app.post("/api/firmware", status_code=201)
async def firmware_upload(rev: str = Form(...), image: UploadFile = File(...)):
    """For builds that never went through CI: becomes the latest image."""
    try:
        return firmware_store().add(rev, await image.read())
    except fw.FirmwareError as e:
        raise HTTPException(400, str(e))


DEBUG_STREAM_DATASET = "device-debug"


@app.post("/api/device/stream", dependencies=[Depends(require_device_token)])
async def device_stream(request: Request, x_whistle_host: str = Header("device"), x_whistle_fw: str = Header("")):
    """Debug mode: the device streams all its mic audio as a chunked body (stream.py has the framing). It is
    saved as one-minute WAV segments in DEBUG_STREAM_DATASET, with silence and a `gaps` entry where the device
    dropped audio. Segments are finished as they fill, so a dropped connection loses at most the last frames."""
    d = data_dir() / DEBUG_STREAM_DATASET
    d.mkdir(parents=True, exist_ok=True)
    rec = StreamRecorder(d, _check_name(re.sub(r"[^A-Za-z0-9_.-]", "_", x_whistle_host)[:64], "host"), x_whistle_fw[:32])
    print(f"[stream] {rec.host} fw={rec.fw} start session={rec.session}", flush=True)
    try:
        async for chunk in request.stream():
            rec.feed(chunk)
            if rec.total > MAX_STREAM_S * SAMPLE_RATE:
                break
    finally:
        summary = rec.close()
        print(f"[stream] {rec.host} end {summary}", flush=True)
    return summary


app.mount("/", StaticFiles(directory=STATIC, html=True), name="static")


def main():
    import uvicorn

    uvicorn.run(
        "whistle_lab.app:app",
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "8000")),
    )
