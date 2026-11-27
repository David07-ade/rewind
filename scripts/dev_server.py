"""Local preview of the Rewind UI with no Sprite, no Claude and no Pinecone.

    .venv/Scripts/python scripts/dev_server.py      # then open http://127.0.0.1:8765
    (REWIND_DEV_PORT=8766 picks another port)

Everything slow or remote is faked:
- extraction is canned from the sample file names (samples/out), with a short delay;
- Claude returns canned answers and letters, and canned {"paths": [...]} / {"pos": ...} picks;
- Pinecone is an in-memory word-overlap index, one per workspace namespace;
- the live activity feed is the real one, slowed a little per step so the stepper shows.

It runs the real multi-tenant app (rewind.tenancy): each browser context gets its own private
workspace (cookie rw_ws), with time travel on that workspace's own local snapshots.
"""
from __future__ import annotations

import json
import os
import random
import re
import sys
import tempfile
import threading
import time
from datetime import date, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from rewind.activity import Activity  # noqa: E402
from rewind.extract import DocInfo  # noqa: E402

HOST, PORT = "127.0.0.1", int(os.environ.get("REWIND_DEV_PORT", "8765"))
RESYNC_SECONDS = 1.0    # how long "Getting your workspace ready…" shows after a boot
STEP_SECONDS = 0.16     # each live activity step takes a beat, so the copilot's stepper is visible
TODAY = date.today()


def _d(days: int) -> str:
    return (TODAY + timedelta(days=days)).isoformat()


# Canned extraction, keyed by a word in the sample's file name. All fictional.
DOCS = {  # first matching key wins, so the more specific names come first
    "renewal": DocInfo("Contracts", "2027-02-01", "Juniper Flats", "Lease renewal offer",
                       1520.0, "USD", "2028-02-29",
                       "Renewal for unit 3B at 1520 USD a month to 2028-02-29. "
                       "90 days' written notice needed to end it."),
    "payment": DocInfo("Receipts", _d(-1), "Northgrid Electric", "Payment receipt",
                       86.4, "USD", None, "Payment confirmation for the electricity bill."),
    "juniper": DocInfo("Contracts", "2026-02-01", "Juniper Flats", "Apartment lease",
                       1450.0, "USD", "2027-01-31",
                       "12-month lease for unit 4B at 1450 USD a month, ending 2027-01-31. "
                       "60 days' written notice needed to end it."),
    "northgrid": DocInfo("Bills", _d(-20), "Northgrid Electric", "Electricity bill",
                         86.4, "USD", _d(5), "Electricity for last month, due in five days."),
    "clearwater": DocInfo("Bills", _d(-30), "Clearwater Utilities", "Water bill",
                          41.75, "USD", _d(-3), "Water and sewer, now overdue."),
    "brightline": DocInfo("Contracts", "2025-03-01", "Brightline Mobile", "Phone contract",
                          39.0, "USD", "2027-03-01",
                          "24-month phone plan at 39 USD a month, renews 2027-03-01."),
    "okafor": DocInfo("Letters", _d(-6), "Dr Okafor Clinic", "Appointment letter",
                      None, None, _d(12), "A check-up appointment, with a form to bring."),
    "maple": DocInfo("Letters", _d(-10), "Maple Court HOA", "Annual dues notice",
                     320.0, "USD", _d(10), "Annual HOA dues of 320 USD."),
    "greenleaf": DocInfo("Receipts", _d(-4), "Greenleaf Market", "Grocery receipt",
                         63.18, "USD", None, "Weekly groceries."),
    "pagebound": DocInfo("Receipts", _d(-9), "Pagebound Books", "Bookshop receipt",
                         24.5, "USD", None, "Two paperbacks."),
}


def fake_extract(path: Path) -> DocInfo | None:
    time.sleep(random.uniform(0.7, 1.6))  # reading is the slow part on the Sprite too
    name = Path(path).name.lower()
    return next((info for key, info in DOCS.items() if key in name), None)


LETTER = """# Notice of non-renewal

[Your name]
[Your address]

{today}

Juniper Flats
Leasing Office

Dear Juniper Flats,

I am writing to give notice that I will not renew my lease for unit 4B, which ends on
31 January 2027. Please take this letter as my 60 days' written notice.

I will arrange a move-out inspection closer to the date, and I would be grateful if you
could confirm how my deposit will be returned.

Kind regards,

[Your name]
"""

ACTION_WORDS = {"delet": "Deleted", "sort": "Sorted", "draft": "Drafted", "upload": "Added",
                "added": "Added", "calendar": "Made a calendar", "made": "Made a calendar",
                "put": "Put"}


def _pick_paths(prompt: str) -> str:
    request = prompt.split("Request:", 1)[1].split("\n", 1)[0].lower()
    listed = [m.group(1) for line in prompt.split("Documents:", 1)[1].splitlines()
              if (m := re.match(r"- (\S+) \(", line.strip()))]
    exact = [p for p in listed if p.lower() in request]  # "Delete filed/Bills/x.pdf"
    if exact:
        return json.dumps({"paths": exact})
    words = {w.rstrip("s") for w in re.findall(r"[a-z]{4,}", request)} - {
        "delete", "remove", "trash", "clean", "back", "that", "them", "with", "from", "they"}
    picked = []
    for line in prompt.split("Documents:", 1)[1].splitlines():
        m = re.match(r"- (\S+) \((.*)\)$", line.strip())
        if m and any(w in (m.group(1) + " " + m.group(2)).lower() for w in words):
            picked.append(m.group(1))
    return json.dumps({"paths": picked})


def _pick_pos(prompt: str) -> str:
    request = prompt.split("Request:", 1)[1].split("\n", 1)[0].lower()
    points = [json.loads(line) for line in prompt.split("Timeline:", 1)[1].splitlines()
              if line.strip().startswith("{")]
    for stem, action in ACTION_WORDS.items():
        if stem in request:
            hits = [p for p in points if (p.get("action") or "").startswith(action)]
            if hits:
                return json.dumps({"pos": hits[-1]["pos"]})
    return json.dumps({"pos": None})


def _organise(prompt: str) -> str:
    """'move filed/x to Folder' in the request -> that move; otherwise file each payment
    receipt beside the bill it pays (same party in Bills)."""
    request = prompt.split("Request:", 1)[1].split("\n", 1)[0]
    listed = re.findall(r"^- (filed/\S+) \(", prompt, re.MULTILINE)
    m = re.search(r"move (filed/\S+?) to (?:the )?([\w &-]+?)(?: folder)?\s*\.?$", request, re.I)
    if m and m.group(1) in listed:
        src = m.group(1)
        dst = f"filed/{m.group(2).strip()}/{src.rsplit('/', 1)[-1]}"
        return json.dumps({"items": [{"op": "move", "path": src, "to": dst,
                                      "reason": "You asked me to move it"}]})
    items = []
    bills = [p for p in listed if p.startswith("filed/Bills/")]
    for p in listed:
        if p.startswith("filed/Receipts/") and "payment" in p:
            party = p.rsplit("/", 1)[-1].split("_")[1] if p.count("_") >= 2 else ""
            if party and any(party in b for b in bills):
                items.append({"op": "move", "path": p, "to": "filed/Bills/" + p.rsplit("/", 1)[-1],
                              "reason": "Keep the payment with the bill it pays"})
    return json.dumps({"items": items})


def _edit(prompt: str) -> str:
    """A visible, deterministic rewrite of the document text."""
    request = prompt.split("Request:", 1)[1].split("\n", 1)[0].lower()
    old = prompt.split("\nDocument (", 1)[1].split("):\n", 1)[1]
    new = old.replace("I am writing to give notice that", "Please accept this letter as formal "
                      "notice that").replace("Kind regards,", "Yours faithfully,")
    if "short" in request:
        paras = new.split("\n\n")
        new = "\n\n".join(p for p in paras if "inspection" not in p)
    if new == old:
        new = old.rstrip("\n") + "\n\nThank you for your help.\n"
    return new


def _compare(prompt: str) -> str:
    """Field-by-field differences between the two canned documents the labels name."""
    labels = re.findall(r"\(document [AB]: ([^)]*)\)", prompt)
    infos = [next((i for k, i in DOCS.items() if k in lab.lower()), None) for lab in labels]
    a, b = (infos + [None, None])[:2]
    if a is None or b is None:
        return json.dumps({"summary": "I couldn't tell these two apart in any important way.",
                           "changes": []})
    changes = []
    for field, attr in (("Who it's from", "party"), ("Title", "title"), ("Amount", "amount"),
                        ("Due or end date", "due_date"), ("Dated", "date")):
        x, y = getattr(a, attr, None), getattr(b, attr, None)
        if attr == "amount":
            x, y = (None if v is None else f"{v:,.2f} USD" for v in (x, y))
        if x != y:
            changes.append({"field": field, "before": "" if x is None else str(x),
                            "after": "" if y is None else str(y)})
    if "notice" in (a.summary + b.summary):
        na, nb = (re.search(r"(\d+) days' written notice", i.summary) for i in (a, b))
        if na and nb and na.group(1) != nb.group(1):
            changes.append({"field": "Notice period", "before": na.group(1) + " days",
                            "after": nb.group(1) + " days"})
    summary = (f"Document B is the {b.title.lower()} from {b.party}; "
               f"{len(changes)} things differ from A." if changes else "They say the same thing.")
    return json.dumps({"summary": summary, "changes": changes})


def fake_claude(prompt: str, **_kw) -> str:
    time.sleep(0.6)
    if prompt.startswith("You help keep a folder"):
        return _organise(prompt)
    if prompt.startswith("Edit the document below"):
        return _edit(prompt)
    if prompt.startswith("Read the two documents at"):
        time.sleep(0.8)
        return _compare(prompt)
    if prompt.startswith("Which of these documents"):
        return _pick_paths(prompt)
    if prompt.startswith("Which point in the timeline"):
        return _pick_pos(prompt)
    if prompt.startswith("Write the letter"):
        return LETTER.format(today=TODAY.strftime("%d %B %Y"))
    if prompt.startswith("Write a short, friendly briefing"):
        body = prompt.split("\n\n", 1)[1]
        return "Here's what needs you soon — the overdue one first.\n\n" + body
    if prompt.startswith("Summarise"):
        items = [line[2:] for line in prompt.splitlines() if line.startswith("- ")]
        return "So far I've: " + "; ".join(i[0].lower() + i[1:] for i in items) + "."
    if prompt.startswith("Answer the question"):
        return _answer(prompt)
    return "OK."


ANSWERS = [  # (words in the question, word in the source path, canned answer)
    (("lease", "juniper", "rent"), "juniper",
     "Your Juniper Flats lease ends on 31 January 2027. You need to give 60 days' written "
     "notice, so send it by 2 December 2026."),
    (("phone", "mobile", "brightline"), "brightline",
     "Your Brightline Mobile plan renews on 1 March 2027 at 39 USD a month."),
    (("greenleaf", "grocer", "spend", "spent"), "greenleaf",
     "You spent 63.18 USD at Greenleaf Market on your weekly groceries."),
    (("water", "clearwater"), "clearwater",
     "Your Clearwater Utilities water bill of 41.75 USD is overdue: it was due three days ago."),
    (("electric", "northgrid", "power"), "northgrid",
     "Your Northgrid Electric bill is 86.40 USD, due in five days."),
    (("hoa", "dues", "maple"), "maple", "Your Maple Court HOA dues are 320 USD, due in ten days."),
    (("doctor", "okafor", "appointment", "clinic"), "okafor",
     "Your check-up with Dr Okafor Clinic is in twelve days. Bring the form in the letter."),
    (("book", "pagebound"), "pagebound",
     "You bought two paperbacks at Pagebound Books for 24.50 USD."),
]


def _answer(prompt: str) -> str:
    """A canned answer plus the USED: line naming the matching source, like the real prompt asks."""
    q = prompt.split("Question:", 1)[1].split("\n", 1)[0].lower()
    paths = re.findall(r"^\[(filed/[^\]]+)\]$", prompt, re.MULTILINE)
    if "summar" in q or "key details" in q:
        known = [(p, next((i for k, i in DOCS.items() if k in p.lower()), None)) for p in paths]
        known = [(p, i) for p, i in known if i]
        named = sorted(((p, i) for p, i in known if i.party.lower() in q or i.title.lower() in q),
                       key=lambda pi: pi[1].title.lower() not in q)  # title matches first
        if named and not re.search(r"\ball\b|everything", q):
            p, i = named[0]
            extra = f" Amount: {i.amount:.2f} {i.currency}." if i.amount else ""
            due = f" Due or ends {i.due_date}." if i.due_date else ""
            return f"{i.title} from {i.party}. {i.summary}{extra}{due}\nUSED: [{p}]"
        if known:
            lines = "\n".join(f"- {i.title} from {i.party}: {i.summary}" for _, i in known)
            return ("Here's a quick summary of what I can see:\n" + lines + "\nUSED: "
                    + ", ".join(f"[{p}]" for p, _ in known))
    for words, key, reply in ANSWERS:
        if any(w in q for w in words):
            used = [p for p in paths if key in p.lower()]
            return reply + (f"\nUSED: [{used[0]}]" if used else "")
    return "Here's what I found in your documents." + (f"\nUSED: [{paths[0]}]" if paths else "")


class SlowActivity(Activity):
    """The real activity feed, with a short pause per step: on the Sprite, reading, moving and
    re-indexing take real time; locally they finish in microseconds and the stepper would blink."""

    def step(self, stage, text, path=None, op=None):
        super().step(stage, text, path, op)
        time.sleep(STEP_SECONDS)


class DevMemory:
    """Pinecone stand-in: records by id, word-overlap search."""

    def __init__(self):
        self.records: dict[str, dict] = {}
        self.lock = threading.Lock()

    def upsert(self, records):
        with self.lock:
            self.records.update({r["_id"]: r for r in records})

    def delete_all(self):
        time.sleep(RESYNC_SECONDS)  # so the "Rebuilding memory…" pill is visible after a boot
        with self.lock:
            self.records.clear()

    def delete(self, ids):
        with self.lock:
            for i in ids:
                self.records.pop(i, None)

    def search(self, q, k=5):
        words = set(re.findall(r"[a-z]{3,}", q.lower()))
        with self.lock:
            scored = [(len(words & set(re.findall(r"[a-z]{3,}", r["text"].lower()))), r)
                      for r in self.records.values()]
        scored.sort(key=lambda s: -s[0])
        if not any(s[0] for s in scored) and re.search(r"summar|everything|all my", q.lower()):
            pass  # "summarise all my documents": a vector index would still return neighbours
        else:
            scored = [s for s in scored if s[0]]
        return [{"path": r["path"], "text": r["text"]} for _, r in scored[:k]]


def main() -> None:
    import uvicorn

    from rewind.tenancy import create_tenant_app, local_deps

    data = Path(tempfile.mkdtemp(prefix="rewind-dev-"))
    memories: dict[str, DevMemory] = {}  # one fake Pinecone namespace per workspace
    lock = threading.Lock()

    def factory(ws_id: str):
        with lock:
            memory = memories.setdefault(f"ws-{ws_id}", DevMemory())
        deps = local_deps(data, ws_id, extract=fake_extract, run_claude=fake_claude, memory=memory)
        deps.activity = SlowActivity()  # one feed per engine, like create_app's default
        return deps

    app = create_tenant_app(
        data, factory, secret="dev-only-secret-not-for-production",
        engine_kw={"restore_delay": 0.3, "rollback_delay": 1.0,
                   "samples_dir": REPO / "samples" / "out"},
        secure_cookie=False)  # plain http on 127.0.0.1
    print(f"Rewind dev server: http://{HOST}:{PORT}  (data: {data})", flush=True)
    print("Each browser context gets its own private workspace.", flush=True)
    print(f"Samples to upload: {REPO / 'samples' / 'out'}", flush=True)
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
