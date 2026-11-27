"""In-memory stand-in for Sprite checkpoints, shared by the tests."""
from pathlib import Path

from rewind.extract import DocInfo
from rewind.jobs import Deps
from rewind.state import read_pos, write_pos


class FakeSprite:
    """checkpoint/restore/list_checkpoints over an in-memory list.

    A restore simulates the Sprite coming back from a checkpoint by writing the
    pos.json the checkpoint captured (that is all the travel logic reads back).
    """

    def __init__(self, root: Path | None = None):
        self.root = Path(root) if root is not None else None
        self.checkpoints: list[dict] = []
        self.pos_at: dict[str, int] = {}
        self.restored: list[str] = []

    def checkpoint(self, comment: str) -> str:
        n = len(self.checkpoints) + 1
        cp_id = f"v{n}"
        self.checkpoints.append({"id": cp_id, "create_time": f"2026-11-25T10:00:00.{n:09d}Z",
                                 "comment": comment})
        if self.root is not None:
            self.pos_at[cp_id] = read_pos(self.root)
        return cp_id

    def restore(self, cp_id: str) -> None:
        if self.root is not None and cp_id in self.pos_at:
            write_pos(self.root, self.pos_at[cp_id])
        self.restored.append(cp_id)  # last, so a test that waits on it sees the disk done

    def list_checkpoints(self) -> list[dict]:
        return list(reversed(self.checkpoints))  # newest first, like sprite-env

    def comments(self) -> list[str]:
        return [c["comment"] for c in self.checkpoints]


class FakeMemory:
    def __init__(self):
        self.deleted = []

    def upsert(self, records):
        pass

    def delete_all(self):
        pass

    def delete(self, ids):
        self.deleted.append(ids)

    def search(self, q, k=5):
        return [{"path": "filed/lease/a.pdf", "text": "Lease ends 2027-01-31"}]


def make_deps(restored=None, extract=None, sprite=None):
    sprite = sprite or FakeSprite()
    if restored is not None:
        sprite.restored = restored
    info = DocInfo(title="Lease", party="Acme Homes", category="lease", date="2026-01-01",
                   amount=None, currency=None, due_date=None, summary="A lease.")
    return Deps(
        extract=extract or (lambda p: info),
        memory=FakeMemory(),
        checkpoint=sprite.checkpoint,
        restore=sprite.restore,
        run_claude=lambda p: "Your lease ends on 2027-01-31.",
        list_checkpoints=sprite.list_checkpoints,
    )
