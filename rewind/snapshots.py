"""Snapshots are Sprite checkpoints, driven through `sprite-env`."""
import json
import re
import subprocess


def subprocess_run(args: list[str]) -> str:
    return subprocess.run(args, check=True, capture_output=True, text=True).stdout


def create_checkpoint(comment: str, run=subprocess_run) -> str:
    out = run(["sprite-env", "checkpoints", "create", "--comment", comment])
    m = re.search(r"\bID:\s*(v\d+)", out)
    if not m:
        raise RuntimeError(f"no checkpoint id in output: {out!r}")
    return m.group(1)


def restore_checkpoint(version: str, run=subprocess_run) -> None:
    run(["sprite-env", "checkpoints", "restore", version])


def list_checkpoints(run=subprocess_run) -> list[dict]:
    out = run(["sprite-env", "checkpoints", "list"])
    start = out.find("[")
    if start < 0:
        raise RuntimeError(f"no checkpoint list in output: {out!r}")
    data, _ = json.JSONDecoder().raw_decode(out[start:])
    return data
