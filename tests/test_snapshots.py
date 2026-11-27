import pytest

from rewind.snapshots import create_checkpoint, restore_checkpoint

SAMPLE = (
    '{"type":"info","data":"Creating checkpoint..."}\n'
    '{"type":"info","data":"  ID: v2"}\n'
    '{"type":"complete","data":"Checkpoint v2 created successfully"}\n'
)


def test_create_parses_id():
    calls = []

    def run(args):
        calls.append(args)
        return SAMPLE

    assert create_checkpoint("before filing", run=run) == "v2"
    assert calls == [["sprite-env", "checkpoints", "create", "--comment", "before filing"]]


def test_create_raises_without_id():
    with pytest.raises(RuntimeError):
        create_checkpoint("x", run=lambda a: "nothing here")


def test_restore_command():
    calls = []
    restore_checkpoint("v3", run=lambda a: calls.append(a) or "")
    assert calls == [["sprite-env", "checkpoints", "restore", "v3"]]


def test_list_checkpoints_parses_json_after_noise():
    from rewind.snapshots import list_checkpoints
    calls = []

    def run(args):
        calls.append(args)
        return 'warming up...\n[{"id":"Current","create_time":"t"},{"id":"v1","create_time":"t","comment":"c"}]\n'

    out = list_checkpoints(run=run)
    assert calls == [["sprite-env", "checkpoints", "list"]]
    assert [c["id"] for c in out] == ["Current", "v1"]
