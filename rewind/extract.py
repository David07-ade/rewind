"""Extract structured info from a document by shelling out to `claude -p`."""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from rewind.limits import ClaudeLimit, is_limit_text

CATEGORIES = ("Receipts", "Bills", "Contracts", "Letters", "Other")
TIMEOUT_S = 180
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
CURRENCY = re.compile(r"^[A-Z]{1,3}$")

# Tools headless Claude must never use. Extraction may only Read its own private copy of
# the one document; answers use no tools.
DENY = ("Bash", "Edit", "Write", "MultiEdit", "NotebookEdit", "WebFetch", "WebSearch", "Task",
        "Glob", "Grep")
# Belt and braces for extraction: secrets Claude must never read, even if a prompt-injected
# document asks it to (deny rules win over allow rules).
DENY_READS = ("Read(//home/**/.rewind.env)", "Read(//proc/**)", "Read(~/.claude/**)")
SAFE_SUFFIX = re.compile(r"^\.[A-Za-z0-9]{1,8}$")
# "default" is a hidden alias in Claude Code 2.1.319; "dontAsk" is the documented
# non-interactive mode: anything not in --allowedTools is denied without a prompt.
PERMISSION_MODE = "dontAsk"


@dataclass
class DocInfo:
    category: str
    date: str | None
    party: str
    title: str
    amount: float | None
    currency: str | None
    due_date: str | None
    summary: str


def read_rule(folder: Path) -> str:
    """A Read permission scoped to `folder` (the `//` prefix means an absolute path)."""
    return "Read(//" + Path(folder).resolve().as_posix().lstrip("/") + "/**)"


def claude_args(prompt: str, *, read_dir: Path | None = None) -> list[str]:
    args = ["claude", "-p", prompt, "--output-format", "json",
            "--permission-mode", PERMISSION_MODE]
    if read_dir is not None:
        folder = Path(read_dir).resolve()
        args += ["--allowedTools", read_rule(folder),
                 "--disallowedTools", ",".join(DENY + DENY_READS),
                 "--add-dir", str(folder), "--max-turns", "4"]
    else:
        args += ["--disallowedTools", ",".join(DENY + ("Read",)), "--max-turns", "1"]
    return args


def child_env() -> dict[str, str]:
    """The environment for `claude`: ours minus Rewind's own settings (REWIND_*)."""
    return {k: v for k, v in os.environ.items() if not k.upper().startswith("REWIND_")}


def parse_result(out: str) -> str:
    d = json.loads(out)
    if isinstance(d, list):
        d = d[-1]
    if not isinstance(d, dict) or d.get("is_error") or "result" not in d:
        msg = (d.get("result") or d.get("subtype")) if isinstance(d, dict) else None
        if is_limit_text(msg if isinstance(msg, str) else None):
            raise ClaudeLimit(msg)
        raise RuntimeError(msg or "claude returned no result")
    return d["result"]


def run_claude(prompt: str, *, read_dir: Path | None = None) -> str:
    """Run headless Claude. With `read_dir` it may Read files in that folder only (and runs
    there); without it, it gets no tools at all."""
    proc = subprocess.run(
        claude_args(prompt, read_dir=read_dir),
        capture_output=True, text=True, timeout=TIMEOUT_S,
        cwd=str(Path(read_dir).resolve()) if read_dir is not None else None,
        env=child_env(),
    )
    try:
        return parse_result(proc.stdout)
    except json.JSONDecodeError:
        tail = (proc.stderr or proc.stdout or "").strip()[-300:]
        if is_limit_text(tail, strict=True):
            raise ClaudeLimit(tail) from None
        raise RuntimeError(f"claude exited {proc.returncode}: {tail}") from None


def build_prompt(path: Path) -> str:
    return (
        f"Read the document at the absolute path {Path(path).resolve()} and "
        "return ONLY a JSON object (no prose, no code fence) with exactly these keys: "
        "category, date, party, title, amount, currency, due_date, summary. "
        f"category must be one of: {', '.join(CATEGORIES)}. "
        "date and due_date are ISO YYYY-MM-DD strings or null. "
        "amount is a number or null. currency is a code like USD or null. "
        "party is the sender or merchant, title a short descriptive title, "
        "summary one or two sentences."
    )


def _date(value) -> str | None:
    return value if isinstance(value, str) and ISO_DATE.match(value) else None


def _currency(value) -> str | None:
    return value if isinstance(value, str) and CURRENCY.match(value) else None


def _parse(text: str) -> DocInfo:
    text = text.strip()
    m = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.DOTALL)
    if m:
        text = m.group(1)
    d = json.loads(text)
    if not isinstance(d, dict):
        raise ValueError("not an object")
    category = d.get("category")
    if category not in CATEGORIES:
        category = "Other"
    amount = d.get("amount")
    if amount is not None:
        try:
            amount = float(amount)
        except (ValueError, TypeError, OverflowError):
            amount = None
        if amount is not None and not math.isfinite(amount):
            amount = None
    return DocInfo(
        category=category,
        date=_date(d.get("date")),
        party=str(d.get("party") or ""),
        title=str(d.get("title") or ""),
        amount=amount,
        currency=_currency(d.get("currency")),
        due_date=_date(d.get("due_date")),
        summary=str(d.get("summary") or ""),
    )


def _private_copy(path: Path) -> tuple[Path, Path]:
    """Copy the document alone into a fresh temp folder, under a neutral name."""
    folder = Path(tempfile.mkdtemp(prefix="rw-doc-"))
    suffix = path.suffix.lower() if SAFE_SUFFIX.match(path.suffix) else ""
    doc = folder / ("document" + suffix)
    try:
        shutil.copyfile(path, doc)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return folder, doc.resolve()


def extract(path: Path, run=None) -> DocInfo | None:
    """Extract one document. By default Claude sees only a private copy of it."""
    path = Path(path)
    folder = None
    try:
        if run is None:
            try:
                folder, doc = _private_copy(path)
            except OSError as e:
                print(f"rewind: extract {path.name}: could not copy: {e!r}",
                      file=sys.stderr, flush=True)
                return None
            run = lambda p: run_claude(p, read_dir=folder)  # noqa: E731
        else:
            doc = path
        prompt = build_prompt(doc)
        for attempt in (1, 2):
            try:
                return _parse(run(prompt))
            except ClaudeLimit:
                raise
            except Exception as e:
                print(f"rewind: extract {path.name} attempt {attempt} failed: {e!r}",
                      file=sys.stderr, flush=True)
        return None
    finally:
        if folder is not None:
            shutil.rmtree(folder, ignore_errors=True)


def private_pair(a: Path, b: Path, ext_a: str = "", ext_b: str = "") -> tuple[Path, Path, Path]:
    """Copy two documents into ONE fresh temp folder as a<ext> and b<ext>; returns
    (folder, copy of a, copy of b). The caller removes the folder."""
    folder = Path(tempfile.mkdtemp(prefix="rw-cmp-"))
    try:
        out = []
        for name, src, ext in (("document-a", a, ext_a), ("document-b", b, ext_b)):
            ext = ext if SAFE_SUFFIX.match(ext) else ""
            dst = folder / (name + ext.lower())
            shutil.copyfile(src, dst)
            out.append(dst.resolve())
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return folder, out[0], out[1]
