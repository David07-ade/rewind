"""On-disk state: the position counter and the document manifest.

The manifest (state/index.json) is the source of truth for what Pinecone should
hold, so a rewound disk can always rebuild the index with `resync`.
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

CHUNK = 90


def _dir(root: Path) -> Path:
    return Path(root) / "state"


def _write_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


def read_pos(root: Path) -> int:
    f = _dir(root) / "pos.json"
    if not f.is_file():
        return 0
    return int(json.loads(f.read_text(encoding="utf-8"))["pos"])


def write_pos(root: Path, pos: int) -> None:
    _write_atomic(_dir(root) / "pos.json", {"pos": pos})


def load_manifest(root: Path) -> dict[str, dict]:
    f = _dir(root) / "index.json"
    if not f.is_file():
        return {}
    return json.loads(f.read_text(encoding="utf-8"))


def save_manifest(root: Path, records: dict[str, dict]) -> None:
    _write_atomic(_dir(root) / "index.json", records)


class Superseded(Exception):
    """A newer engine for the same workspace took over the resync."""


class ResyncGuard:
    """Shared by every engine of one workspace: one resync at a time, and the newest engine
    wins. next() hands out a generation; an older generation's resync stops at its next step."""

    def __init__(self):
        self.lock = threading.Lock()
        self._gen = 0
        self._gen_lock = threading.Lock()

    def next(self) -> int:
        with self._gen_lock:
            self._gen += 1
            return self._gen

    def current(self, gen: int) -> bool:
        return self._gen == gen


def resync(root: Path, memory, alive=None) -> int:
    """Wipe Pinecone and rebuild it from the manifest. Returns the record count. `alive()`
    returning False (a newer engine took over) raises Superseded between the steps."""
    def check() -> None:
        if alive is not None and not alive():
            raise Superseded()

    check()
    records = list(load_manifest(root).values())
    memory.delete_all()
    for i in range(0, len(records), CHUNK):
        check()
        memory.upsert(records[i:i + CHUNK])
    return len(records)
