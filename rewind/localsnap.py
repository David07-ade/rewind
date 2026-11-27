"""Local snapshot store: a drop-in for the Sprite checkpoint calls, scoped to one workspace root.

File content lives in a shared content-addressed dir (one file per sha); each snapshot is a
small JSON manifest {id, create_time, comment, tree: {relpath: sha}}.
"""
import hashlib
import json
import logging
import os
import re
import shutil
import threading
from datetime import datetime, timezone
from pathlib import Path

TOP_DIRS = ("inbox", "filed", "trash", "journal", "state")
_SHA = re.compile(r"[0-9a-f]{64}")
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()
log = logging.getLogger(__name__)


def _lock_for(store: Path) -> threading.Lock:
    key = str(Path(store).resolve())
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.Lock())


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _atomic_write(dest: Path, data: bytes) -> None:
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, dest)


def _remove(p: Path) -> None:
    """Remove a file, symlink or directory tree at p (never follows symlinks)."""
    if p.is_symlink() or p.is_file():
        try:
            p.unlink()
        except (PermissionError, IsADirectoryError):
            p.rmdir()
    elif p.is_dir():
        shutil.rmtree(p)


def _sha_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class LocalSnapshots:
    def __init__(self, root: Path, store: Path, cas: Path):
        self.root, self.store, self.cas = Path(root), Path(store), Path(cas)
        self.store.mkdir(parents=True, exist_ok=True)
        self.cas.mkdir(parents=True, exist_ok=True)
        self._lock = _lock_for(self.store)
        self._headers: dict[str, tuple[tuple[int, int], dict]] = {}  # name -> (stat key, header)

    def _next_n(self) -> int:
        ns = [int(p.stem) for p in self.store.glob("*.json") if p.stem.isdigit()]
        return max(ns, default=0) + 1

    def _files(self, root: Path):
        for dirpath, _dirs, names in os.walk(root):
            for n in names:
                p = Path(dirpath) / n
                yield p, p.relative_to(root).as_posix()

    def checkpoint(self, comment: str) -> str:
        with self._lock:
            tree = {}
            for p, rel in self._files(self.root):
                if rel.endswith(".rw-restore.tmp") or p.is_symlink():
                    continue
                try:
                    data = p.read_bytes()
                except (FileNotFoundError, IsADirectoryError):
                    continue
                sha = hashlib.sha256(data).hexdigest()
                dest = self.cas / sha
                if not dest.exists():
                    _atomic_write(dest, data)
                tree[rel] = sha
            n = self._next_n()
            tmp = self.store / f".{os.getpid()}.{threading.get_ident()}.manifest.tmp"
            try:
                while True:
                    entry = {"id": f"v{n}", "create_time": _now(), "comment": comment, "tree": tree}
                    data = json.dumps(entry).encode()
                    target = self.store / f"{n}.json"
                    tmp.write_bytes(data)
                    try:
                        os.link(tmp, target)
                        return entry["id"]
                    except FileExistsError:
                        n += 1
                        continue
                    except OSError:
                        pass  # hard links unsupported: fall back to exclusive create
                    try:
                        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
                    except FileExistsError:
                        n += 1
                        continue
                    with os.fdopen(fd, "wb") as f:
                        f.write(data)
                    return entry["id"]
            finally:
                try:
                    tmp.unlink()
                except FileNotFoundError:
                    pass

    def list(self) -> list[dict]:
        """Newest first. Manifests are write-once, so each one's header is parsed once and
        cached (keyed by size and mtime, in case a store is wiped and refilled)."""
        with self._lock:
            entries = []
            names = set()
            for p in self.store.glob("*.json"):
                if p.stem.isdigit():
                    names.add(p.name)
                    try:
                        st = p.stat()
                        key = (st.st_size, st.st_mtime_ns)
                        hit = self._headers.get(p.name)
                        if hit is None or hit[0] != key:
                            e = json.loads(p.read_text())
                            hit = (key, {k: e[k] for k in ("id", "create_time", "comment")})
                            self._headers[p.name] = hit
                        entries.append((int(p.stem), dict(hit[1])))
                    except (OSError, ValueError, KeyError, TypeError):
                        log.warning("skipping unreadable snapshot manifest %s", p)
            for gone in set(self._headers) - names:
                del self._headers[gone]
        out = [e for _, e in sorted(entries, key=lambda t: -t[0])]
        return [{"id": "Current", "create_time": _now(), "comment": ""}] + out

    def _validate(self, tree, root: Path) -> None:
        if not isinstance(tree, dict):
            raise ValueError("snapshot tree is not a mapping")
        for rel, sha in tree.items():
            if (not isinstance(rel, str) or not rel or "\\" in rel or rel.startswith("/")
                    or re.match(r"^[A-Za-z]:", rel)):
                raise ValueError(f"unsafe path in snapshot: {rel!r}")
            parts = rel.split("/")
            if any(x in ("", ".", "..") for x in parts):
                raise ValueError(f"unsafe path in snapshot: {rel!r}")
            cur = root
            for part in parts:
                cur = cur / part
                if cur.is_symlink():
                    raise ValueError(f"symlink in path: {rel!r}")
            if root not in (root / rel).resolve().parents:
                raise ValueError(f"path escapes workspace: {rel!r}")
            if not isinstance(sha, str) or not _SHA.fullmatch(sha):
                raise ValueError(f"bad sha for {rel!r}")
            blob = self.cas / sha
            if not blob.is_file():
                raise ValueError(f"missing blob {sha} for {rel!r}")
            if _sha_of(blob) != sha:
                raise ValueError(f"corrupt blob {sha} for {rel!r}")

    def restore(self, version: str) -> None:
        m = re.fullmatch(r"v(\d+)", version or "")
        path = self.store / f"{m.group(1)}.json" if m else None
        if not path or not path.is_file():
            raise KeyError(version)
        try:
            tree = json.loads(path.read_text())["tree"]
        except (OSError, ValueError, KeyError, TypeError):
            raise KeyError(version)
        with self._lock:
            root = self.root.resolve()
            self._validate(tree, root)
            keep = set(tree)
            # 1. delete extras
            for p, rel in list(self._files(root)):
                if rel not in keep:
                    p.unlink()
            # 2. write targets, clearing file/dir type conflicts
            for rel, sha in tree.items():
                dest = root / rel
                if dest.is_file() and not dest.is_symlink() and _sha_of(dest) == sha:
                    continue
                data = (self.cas / sha).read_bytes()
                if hashlib.sha256(data).hexdigest() != sha:
                    raise ValueError(f"corrupt blob {sha} for {rel!r}")
                cur = root
                for part in rel.split("/")[:-1]:
                    cur = cur / part
                    if cur.is_symlink() or (cur.exists() and not cur.is_dir()):
                        _remove(cur)
                    cur.mkdir(exist_ok=True)
                if dest.is_symlink() or dest.is_dir():
                    _remove(dest)
                tmp = dest.with_name(f".{dest.name}.rw-restore.tmp")
                tmp.write_bytes(data)
                os.replace(tmp, dest)
            # 3. prune empty real directories, keep top-level ones
            for dirpath, _dirs, _names in os.walk(root, topdown=False):
                d = Path(dirpath)
                if d == root or (d.parent == root and d.name in TOP_DIRS):
                    continue
                if d.is_dir() and not d.is_symlink() and not any(d.iterdir()):
                    d.rmdir()
            for d in TOP_DIRS:
                (root / d).mkdir(exist_ok=True)
