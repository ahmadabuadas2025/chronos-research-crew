"""Run log: every run writes its brief, step outputs and tool calls to runs/<run_id>/.

events.jsonl is append-only (one JSON object per line: run_started, agent_started, tool_call,
agent_finished, handoff, provider_switch, limit_hit, checkpoint, run_finished, ...). The dashboard
tails it to show agents working live, so CLI runs and web runs look the same.
"""
from __future__ import annotations

import contextvars
import json
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from . import settings

_current: contextvars.ContextVar["RunLog | None"] = contextvars.ContextVar("current_run", default=None)
# Fallback for tools that CrewAI runs on worker threads (contextvars do not follow them).
_last_entered: "RunLog | None" = None

AGENTS = [
    ("planner", "Gap Planner"),
    ("researcher", "Regional Researcher"),
    ("image_scout", "Image Scout"),
    ("verifier", "Verifier"),
    ("resolver", "Conflict Resolver"),
    ("translator", "Translator"),
    ("manager", "Research Manager"),
]
AGENT_NAMES = dict(AGENTS)


def _default(o: Any) -> Any:
    if isinstance(o, BaseModel):
        return o.model_dump(mode="json")
    return str(o)


def jsonable(obj: Any) -> Any:
    return json.loads(json.dumps(obj, default=_default, ensure_ascii=False))


class RunLog:
    def __init__(self, mode: str, label: str = "", run_id: str | None = None):
        settings.ensure_dirs()
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.run_id = run_id or f"{stamp}-{mode}-{uuid.uuid4().hex[:6]}"
        self.dir: Path = settings.RUNS / self.run_id
        resumed = (self.dir / "events.jsonl").exists()
        self.dir.mkdir(parents=True, exist_ok=True)
        self.mode = mode
        self.label = label
        self._lock = threading.Lock()
        self._seq = self._last_seq() if resumed else 0
        self._token = None
        self.active_agent: str | None = None
        self.provider: dict | None = None
        if not resumed:
            self.write_json("run.json", {"run_id": self.run_id, "mode": mode, "label": label,
                                         "started": datetime.now(timezone.utc).isoformat()})

    def _last_seq(self) -> int:
        evs = read_events(self.run_id)
        return evs[-1]["seq"] if evs else 0

    def __enter__(self) -> "RunLog":
        global _last_entered
        self._token = _current.set(self)
        _last_entered = self
        return self

    def __exit__(self, *exc) -> None:
        global _last_entered
        if self._token is not None:
            _current.reset(self._token)
        if _last_entered is self:
            _last_entered = None

    def emit(self, type: str, message: str = "", agent: str | None = None, **data: Any) -> dict:
        with self._lock:
            self._seq += 1
            event = {"seq": self._seq, "ts": datetime.now(timezone.utc).isoformat(), "run_id": self.run_id,
                     "type": type, "agent": agent, "message": message, "data": jsonable(data)}
            with open(self.dir / "events.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(event, ensure_ascii=False) + "\n")
        return event

    def write_json(self, name: str, obj: Any) -> Path:
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(jsonable(obj), ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)  # atomic: a crash never leaves half a checkpoint
        return path

    def write_text(self, name: str, text: str) -> Path:
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path


def current() -> RunLog | None:
    return _current.get() or _last_entered


def bind(run: RunLog | None):
    """Bind a run in another thread (contextvars do not cross threads)."""
    return _current.set(run)


def read_events(run_id: str, after: int = 0) -> list[dict]:
    path = settings.RUNS / run_id / "events.jsonl"
    if not path.exists():
        return []
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue  # partially written line; picked up next poll
            if ev.get("seq", 0) > after:
                out.append(ev)
    return out


def list_runs(limit: int = 40) -> list[dict]:
    if not settings.RUNS.exists():
        return []
    out = []
    for d in sorted((p for p in settings.RUNS.iterdir() if p.is_dir()), reverse=True)[:limit]:
        meta = {}
        if (d / "run.json").exists():
            try:
                meta = json.loads((d / "run.json").read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                pass
        evs = read_events(d.name)
        fin = next((e for e in reversed(evs) if e["type"] == "run_finished"), None)
        meta.update({"run_id": d.name, "events": len(evs),
                     "status": (fin or {}).get("data", {}).get("status") or ("finished" if fin else "running"),
                     "message": (fin or (evs[-1] if evs else {})).get("message", "")})
        out.append(meta)
    return out
