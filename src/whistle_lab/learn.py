"""Learn-by-whistling: a session collects a few takes of a new pattern from one node's mic, then checks the
takes against each other, against the existing patterns and against stored non-pattern audio before the
pattern is added to the library.

All checks use the production detector (`detect.detect`: ρ̂ ≥ threshold, no veto), so a new pattern is
accepted only if it would itself be detected from the takes it was built from, and stays quiet elsewhere."""
import json
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from scipy.io import wavfile
from scipy.signal import resample_poly

from . import detect as det
from . import notes, search

STAGING = "learn-staging"
NEW = "new"                # key of the candidate template in detect()'s dict
DONE_TTL_S = 600           # a finished session waits this long for accept
RETAIN_S = 3600            # ... and any ended session stays readable this long

clock = time.monotonic


def load_clip(wav_path: Path) -> tuple[np.ndarray, int]:
    sr, x = wavfile.read(wav_path)
    if x.ndim > 1:
        x = x.mean(axis=1)
    return (x / float(-np.iinfo(x.dtype).min) if x.dtype.kind == "i" else x).astype(np.float64), sr


def at_16k(wav_path: Path) -> np.ndarray:
    x, sr = load_clip(wav_path)
    return resample_poly(x, search.FS, sr)


def assess_take(wav_path: Path) -> str | None:
    """Why the clip can't serve as a take (the device trigger's own rule: a >=3-note event), else None."""
    n_min = notes.Params().min_notes_to_forward
    return None if notes.device_events(at_16k(wav_path).astype(np.float32)) else f"no whistle of {n_min}+ notes"


def _verdict(x, sr, tpls):
    res = det.detect(x, sr, tpls)
    best = res["candidates"][0]
    return res, dict(detected=res["detected"], rho=best["rho"], veto=best["veto"])


def agreement(clips: list[np.ndarray]) -> dict:
    """Leave-one-out: each take must be detected by the template built from the others."""
    per_take = []
    for i, x in enumerate(clips):
        tpl = det.template_from_clips(clips[:i] + clips[i + 1:])
        per_take.append(_verdict(x, search.FS, {NEW: tpl})[1] if tpl else
                        dict(detected=False, rho=None, veto="the other takes don't form a template"))
    return dict(ok=all(t["detected"] for t in per_take), per_take=per_take)


def too_close(clips: list[np.ndarray], library: dict) -> list[str]:
    """Labels of existing patterns that detect any of the takes."""
    if not library:
        return []
    hits = (det.detect(x, search.FS, library) for x in clips)
    return sorted({r["label"] for r in hits if r["detected"]})


def false_alarms(clips: list[np.ndarray], negatives: list[Path]) -> dict:
    """The template built from all takes, replayed over audio known not to contain the pattern."""
    tpl = det.template_from_clips(clips)
    n, seen, seconds = 0, 0, 0.0
    for path in negatives if tpl else []:
        x, sr = load_clip(path)
        if len(x) / sr < 0.2:
            continue
        seen, seconds = seen + 1, seconds + len(x) / sr
        n += det.detect(x, sr, {NEW: tpl})["detected"]
    hours = seconds / 3600
    return dict(n=n, clips=seen, hours=round(hours, 4), per_hour=round(n / hours, 2) if hours else 0.0)


def run_checks(clips: list[np.ndarray], library: dict, negatives: list[Path]) -> dict:
    checks = dict(agree=agreement(clips), too_close=too_close(clips, library),
                  false_alarms=false_alarms(clips, negatives))
    checks["ok"] = checks["agree"]["ok"] and not checks["too_close"] and checks["false_alarms"]["n"] == 0
    return checks


@dataclass
class Take:
    id: str
    ok: bool
    reason: str | None = None


@dataclass
class Session:
    id: str
    label: str
    node: str
    n_takes: int
    staging: Path
    deadline: float
    state: str = "waiting"    # waiting | checking | done | expired | cancelled | accepted
    takes: list[Take] = field(default_factory=list)
    checks: dict | None = None
    ended: float = 0.0

    @property
    def good(self) -> list[Take]:
        return [t for t in self.takes if t.ok]

    @property
    def live(self) -> bool:
        return self.state in ("waiting", "checking")

    def wav(self, take: Take) -> Path:
        return self.staging / f"{take.id}.wav"

    def end(self, state: str):
        self.state, self.ended = state, clock()

    def discard_takes(self):
        for t in self.takes:
            self.wav(t).unlink(missing_ok=True)
            self.wav(t).with_suffix(".json").unlink(missing_ok=True)

    def view(self) -> dict:
        out = dict(id=self.id, state=self.state, label=self.label, node=self.node, n_takes=self.n_takes,
                   takes=[{k: v for k, v in vars(t).items() if v is not None} for t in self.takes])
        return out | ({"checks": self.checks} if self.checks else {})


class Sessions:
    def __init__(self):
        self._by_id: dict[str, Session] = {}

    def start(self, label, node, n_takes, timeout_s, staging: Path) -> Session:
        self.sweep()
        s = Session(uuid.uuid4().hex[:8], label, node, n_takes, staging, clock() + timeout_s)
        self._by_id[s.id] = s
        return s

    def get(self, sid: str) -> Session | None:
        self.sweep()
        return self._by_id.get(sid)

    def live_for(self, node: str) -> Session | None:
        self.sweep()
        return next((s for s in self._by_id.values() if s.live and s.node == node), None)

    def collecting_for(self, *names: str) -> Session | None:
        """The session waiting for takes from a node, which the trigger upload may name by node id or host."""
        self.sweep()
        return next((s for s in self._by_id.values() if s.state == "waiting" and s.node in names), None)

    def sweep(self):
        now = clock()
        for s in list(self._by_id.values()):
            if s.state in ("waiting", "checking", "done") and now > s.deadline:
                s.discard_takes()
                s.end("expired")
            elif not s.live and s.state != "done" and now - s.ended > RETAIN_S:
                del self._by_id[s.id]


def move_takes(session: Session, dest: Path):
    """Good takes join the library under the session's label; the rest are discarded."""
    dest.mkdir(exist_ok=True)
    for t in session.takes:
        if t.ok:
            meta = {**json.loads(session.wav(t).with_suffix(".json").read_text()),
                    "dataset": dest.name, "label": session.label, "learn_session": session.id}
            (dest / f"{t.id}.json").write_text(json.dumps(meta, indent=2))
            session.wav(t).replace(dest / f"{t.id}.wav")
            session.wav(t).with_suffix(".json").unlink()
    session.discard_takes()
