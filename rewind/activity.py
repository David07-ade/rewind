"""A live activity feed per workspace engine: what the current operation is doing, step by step.

An operation calls start(label), then step(stage, text, path=None) as it goes, then done(text)
or fail(text). /status shows snapshot(). Thread-safe; only the latest operation is kept."""
from __future__ import annotations

import threading
from datetime import datetime, timezone

MAX_STEPS = 40
STAGES = ("checkpoint", "read", "extract", "folder", "move", "rename", "trash", "recover",
          "restore", "edit", "memory", "done")


class Activity:
    def __init__(self, base: int = 0):
        """base: the first op id is base + 1 (create_app passes a time-based base so ids stay
        unique across engine recycles and the UI never mistakes a new op for an old card)."""
        self._lock = threading.Lock()
        self._op: str | None = None
        self._state = "idle"
        self._steps: list[dict] = []
        self._id = int(base)

    def _mine(self, op) -> bool:
        """Calls that name an op id only count while that op is the current, running one."""
        return op is None or (op == self._id and self._state == "running")

    def _add(self, stage: str, text: str, path: str | None) -> None:
        s = {"t": datetime.now(timezone.utc).isoformat(timespec="seconds"),
             "stage": stage, "text": str(text)[:300]}
        if path:
            s["path"] = str(path)[:300]
        self._steps.append(s)
        del self._steps[:-MAX_STEPS]

    def start(self, op: str) -> int:
        """Begin a new operation; returns its id (pass it as `op=` to stay out of later ops)."""
        with self._lock:
            self._id += 1
            self._op, self._state, self._steps = str(op)[:200], "running", []
            return self._id

    def step(self, stage: str, text: str, path: str | None = None, op: int | None = None) -> None:
        with self._lock:
            if self._mine(op):
                self._add(stage, text, path)

    def done(self, text: str = "Done", op: int | None = None) -> None:
        with self._lock:
            if self._mine(op):
                self._add("done", text, None)
                self._state = "done"

    def fail(self, text: str = "Something went wrong", op: int | None = None) -> None:
        with self._lock:
            if self._mine(op):
                self._add("done", text, None)
                self._state = "failed"

    def snapshot(self) -> dict:
        with self._lock:
            return {"id": self._id, "op": self._op, "state": self._state, "steps": [dict(s) for s in self._steps]}


class _Null:
    def start(self, *a, **k): return 0
    def step(self, *a, **k): pass
    def done(self, *a, **k): pass
    def fail(self, *a, **k): pass


NULL = _Null()


def of(deps):
    """The engine's feed hung on its deps, or a no-op feed."""
    return getattr(deps, "activity", None) or NULL
