"""Tenancy: one private workspace per visitor behind a signed cookie, optional accounts."""
import hashlib
import hmac
import json
import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rewind import tenancy
from rewind.extract import DocInfo
from rewind.tenancy import WS_COOKIE, create_tenant_app, local_deps, valid_id as valid

SECRET = "test-secret-0123456789abcdef"
INFO = DocInfo(title="Lease", party="Acme Homes", category="lease", date="2026-01-01",
               amount=None, currency=None, due_date=None, summary="A lease.")


class NsMemory:
    def __init__(self, namespace):
        self.namespace = namespace
        self.records = {}
        self.cleared = 0

    def upsert(self, records):
        self.records.update({r["_id"]: r for r in records})

    def delete_all(self):
        self.cleared += 1
        self.records.clear()

    def delete(self, ids):
        for i in ids:
            self.records.pop(i, None)

    def search(self, q, k=5):
        return [{"path": r["path"], "text": r.get("text", "")} for r in self.records.values()][:k]


@pytest.fixture
def tenant(tmp_path):
    return make_tenant(tmp_path)


def make_tenant(tmp_path, **kw):
    data = tmp_path / "data"
    mems: dict[str, list[NsMemory]] = {}

    def factory(ws_id):
        m = NsMemory(f"ws-{ws_id}")
        mems.setdefault(ws_id, []).append(m)
        return local_deps(data, ws_id, extract=lambda p: INFO,
                          run_claude=lambda p, **_k: "Your lease ends soon.", memory=m)

    engine = {"sync_on_start": False, "restore_delay": 0, "rollback_delay": 0}
    engine.update(kw.pop("engine_kw", {}))
    app = create_tenant_app(data, factory, secret=SECRET, engine_kw=engine, **kw)
    return app, mems, data


def visit(app, ip="9.9.9.9"):
    c = TestClient(app, base_url="https://testserver", headers={"fly-client-ip": ip})
    r = c.get("/")
    assert r.status_code == 200, r.text
    return c


def ws_of(c) -> str:
    return c.cookies.get(WS_COOKIE).split(".", 1)[0]


def sign(ws_id: str) -> str:
    return ws_id + "." + hmac.new(SECRET.encode(), b"ws:" + ws_id.encode(), hashlib.sha256).hexdigest()


def wait(pred, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


# ---- cookies ----

def test_first_visit_issues_signed_cookie_and_workspace(tenant):
    app, _, data = tenant
    c = TestClient(app, base_url="https://testserver")
    r = c.get("/")
    assert r.status_code == 200
    sc = r.headers["set-cookie"]
    assert WS_COOKIE in sc and "HttpOnly" in sc and "Secure" in sc and "samesite=lax" in sc.lower()
    assert "Max-Age=31536000" in sc
    ws = ws_of(c)
    assert len(ws) == 32 and int(ws, 16) >= 0
    for d in ("inbox", "filed", "trash", "journal", "state"):
        assert (data / "ws" / ws / d).is_dir()
    assert c.get("/").headers.get("set-cookie") is None  # a valid cookie is kept


def test_forged_cookie_gets_new_workspace(tenant):
    app, _, _ = tenant
    a = visit(app)
    real = ws_of(a)
    c = TestClient(app, base_url="https://testserver")
    r = c.get("/", headers={"cookie": f"{WS_COOKIE}={real}.{'0' * 64}"})
    assert r.status_code == 200
    issued = r.headers["set-cookie"].split("=", 1)[1].split(".", 1)[0]
    assert valid(issued) and issued != real


def test_bad_ids_rejected_even_with_valid_signature(tenant):
    app, _, data = tenant
    c = TestClient(app, base_url="https://testserver")
    for bad in ("..%2F" + "a" * 27, "A" * 32, "a" * 31, "a" * 33, "b" * 32):  # b*32: never issued
        assert c.get("/files", headers={"cookie": f"{WS_COOKIE}={sign(bad)}"}).status_code == 401
    assert not (data / "ws" / ("b" * 32)).exists()


def test_api_without_cookie_does_not_create_workspace(tenant):
    app, _, data = tenant
    c = TestClient(app, base_url="https://testserver")
    r = c.get("/files")
    assert r.status_code == 401 and r.json()["kind"] == "error"
    assert c.post("/chat", json={"message": "hi"}).status_code == 401
    assert not (data / "ws").exists() or not any((data / "ws").iterdir())


def test_health_outer_and_per_workspace(tenant):
    app, _, _ = tenant
    c = TestClient(app, base_url="https://testserver")
    assert c.get("/health").json() == {"ok": True}
    a = visit(app)
    h = a.get("/health").json()
    assert h["ok"] is True and len(h["boot"]) == 32


def test_static_served_by_outer(tenant):
    app, _, _ = tenant
    c = TestClient(app, base_url="https://testserver")
    assert c.get("/static/app.js").status_code == 200


# ---- isolation ----

def _upload(c, name="lease.txt", data=b"lease text"):
    r = c.post("/upload", files=[("files", (name, data))])
    assert r.status_code == 200, r.text
    return r.json()


def test_two_cookie_jars_are_isolated(tenant):
    app, mems, data = tenant
    a, b = visit(app, "1.1.1.1"), visit(app, "2.2.2.2")
    wa, wb = ws_of(a), ws_of(b)
    assert wa != wb
    _upload(a)
    assert a.get("/files").json()["inbox"] == ["lease.txt"]
    assert b.get("/files").json() == {"inbox": [], "filed": []}
    assert not (data / "ws" / wb / "inbox" / "lease.txt").exists()
    # timeline
    ta = [p["action"] for p in a.get("/timeline").json()["points"]]
    tb = [p["action"] for p in b.get("/timeline").json()["points"]]
    assert "Added 1 document" in ta and "Added 1 document" not in tb
    # sort -> events + a proposal in A only
    assert a.post("/chat", json={"message": "sort my inbox"}).json()["kind"] == "job_started"
    assert wait(lambda: a.get("/status").json()["state"] == "proposal")
    sa = a.get("/status").json()
    assert sa["events"] and "proposal" in sa
    sb = b.get("/status").json()
    assert sb["events"] == [] and sb["state"] == "idle" and "proposal" not in sb
    token = sa["proposal"]["token"]
    r = b.post("/apply", json={"token": token}).json()
    assert r["kind"] == "error"  # B can't approve A's proposal
    assert a.get("/status").json()["state"] == "proposal"
    # memory namespaces
    assert all(m.namespace == f"ws-{wa}" for m in mems[wa])
    assert all(m.namespace == f"ws-{wb}" for m in mems[wb])
    r = a.post("/apply", json={"token": token}).json()
    assert r["kind"] == "applied"
    assert any(mems[wa][-1].records.values())
    assert not any(m.records for m in mems[wb])
    # travel in A leaves B alone
    _upload(b, "phone.txt", b"phone")
    pts = a.get("/timeline").json()["points"]
    start = next(p for p in pts if p["pos"] == 0)
    boot_a, boot_b = a.get("/health").json()["boot"], b.get("/health").json()["boot"]
    r = a.post("/travel", json={"pos": 0, "id": start["id"]}).json()
    assert r["moving"] is True
    assert wait(lambda: a.get("/health").json()["boot"] != boot_a)
    assert a.get("/files").json() == {"inbox": [], "filed": []}
    assert b.get("/files").json()["inbox"] == ["phone.txt"]
    assert b.get("/health").json()["boot"] == boot_b
    # snapshots live in separate stores
    assert (data / "snap" / wa).is_dir() and (data / "snap" / wb).is_dir()


def test_restore_recycles_only_that_workspace(tenant):
    app, _, _ = tenant
    a, b = visit(app, "1.1.1.1"), visit(app, "2.2.2.2")
    _upload(a)
    reg = app.state.registry
    inst_b = reg.live[ws_of(b)]
    boot_a, boot_b = a.get("/health").json()["boot"], b.get("/health").json()["boot"]
    start = next(p for p in a.get("/timeline").json()["points"] if p["pos"] == 0)
    a.post("/travel", json={"pos": 0, "id": start["id"]})
    assert wait(lambda: a.get("/health").json()["boot"] != boot_a)
    assert b.get("/health").json()["boot"] == boot_b
    assert reg.live[ws_of(b)] is inst_b
    assert a.get("/status").json()["state"] == "idle"


def test_shared_limits_across_workspaces(tenant):
    app, _, _ = tenant
    a, b = visit(app, "1.1.1.1"), visit(app, "2.2.2.2")
    reg = app.state.registry
    ia, ib = reg.live[ws_of(a)], reg.live[ws_of(b)]
    assert ia.app.state.limits is ib.app.state.limits is app.state.limits
    assert ia.deps is not ib.deps
    assert ia.deps.diff_slot is app.state.limits.diff_slot


# ---- eviction ----

def test_eviction_drops_idle_but_never_busy(tmp_path):
    app, _, _ = make_tenant(tmp_path, max_live=1)
    reg = app.state.registry
    a = visit(app, "1.1.1.1")
    wa = ws_of(a)
    inst_a = reg.live[wa]
    busy = {"v": True}
    inst_a.app.state.is_busy = lambda: busy["v"]
    b = visit(app, "2.2.2.2")
    assert reg.live[wa] is inst_a  # busy: kept, even over the limit
    assert ws_of(b) in reg.live
    busy["v"] = False
    visit(app, "3.3.3.3")
    assert wa not in reg.live
    assert len(reg.live) <= 2
    # an evicted workspace comes back with its files
    assert a.get("/files").status_code == 200


def test_pending_proposal_counts_as_busy(tenant):
    app, _, _ = tenant
    a = visit(app)
    _upload(a)
    a.post("/chat", json={"message": "sort my inbox"})
    inst = app.state.registry.live[ws_of(a)]
    assert wait(lambda: a.get("/status").json()["state"] == "proposal")
    assert inst.app.state.is_busy()


# ---- accounts ----

def test_account_signup_logout_login_restores_workspace(tenant):
    app, _, data = tenant
    a = visit(app, "1.1.1.1")
    wa = ws_of(a)
    _upload(a)
    assert a.get("/account").json() == {"email": None}
    r = a.post("/account/signup", json={"email": "Me@Example.com ", "password": "hunter22!"})
    assert r.status_code == 200 and r.json() == {"email": "me@example.com"}
    assert a.get("/account").json() == {"email": "me@example.com"}
    r = a.post("/account/logout", json={})
    assert r.status_code == 200 and r.json() == {"email": None}
    assert a.cookies.get(WS_COOKIE) is None
    a.get("/")
    assert ws_of(a) != wa
    assert a.get("/files").json()["inbox"] == []
    r = a.post("/account/login", json={"email": "me@example.com", "password": "hunter22!"})
    assert r.status_code == 200 and r.json() == {"email": "me@example.com", "switched": True}
    assert ws_of(a) == wa
    assert a.get("/files").json()["inbox"] == ["lease.txt"]
    # device B
    b = visit(app, "2.2.2.2")
    b.post("/account/login", json={"email": "ME@example.com", "password": "hunter22!"})
    assert ws_of(b) == wa
    # accounts file: outside every workspace, no plaintext password
    raw = (data / "accounts.json").read_text()
    assert "hunter22!" not in raw and "me@example.com" in raw
    assert not any("accounts" in p.name for p in (data / "ws").rglob("*"))


def test_duplicate_signup_409(tenant):
    app, _, _ = tenant
    a, b = visit(app, "1.1.1.1"), visit(app, "2.2.2.2")
    a.post("/account/signup", json={"email": "x@y.io", "password": "password1"})
    r = b.post("/account/signup", json={"email": "X@y.io", "password": "password2"})
    assert r.status_code == 409
    assert r.json()["reply"] == "That email already has an account — sign in instead."
    assert b.get("/account").json() == {"email": None}


def test_signup_binds_only_the_current_workspace(tenant):
    app, _, _ = tenant
    a = visit(app, "1.1.1.1")
    a.post("/account/signup", json={"email": "x@y.io", "password": "password1"})
    r = a.post("/account/signup", json={"email": "z@y.io", "password": "password1"})
    assert r.status_code == 409  # this workspace already has an account
    c = TestClient(app, base_url="https://testserver")
    r = c.post("/account/signup", json={"email": "q@y.io", "password": "password1"})
    assert r.status_code == 401  # no workspace cookie: nothing to bind


def test_signup_validation(tenant):
    app, _, _ = tenant
    a = visit(app)
    for email, pw in (("nope", "password1"), ("a@b", "password1"), ("a b@c.d", "password1"),
                      ("a@b.co", "short")):
        r = a.post("/account/signup", json={"email": email, "password": pw})
        assert r.status_code == 400 and r.json()["kind"] == "error"
    assert a.get("/account").json() == {"email": None}


def test_bad_password_is_throttled(tenant):
    app, _, _ = tenant
    a = visit(app, "5.5.5.5")
    a.post("/account/signup", json={"email": "x@y.io", "password": "password1"})
    b = visit(app, "6.6.6.6")
    wb = ws_of(b)
    for _ in range(5):
        r = b.post("/account/login", json={"email": "x@y.io", "password": "wrong-one"})
        assert r.status_code == 401
    r = b.post("/account/login", json={"email": "x@y.io", "password": "password1"})
    assert r.status_code == 429
    assert ws_of(b) == wb  # not switched
    r = b.post("/account/login", json={"email": "nobody@y.io", "password": "password1"},
               headers={"fly-client-ip": "7.7.7.7"})
    assert r.status_code == 401 and r.json()["reply"] == tenancy.BAD_LOGIN


def test_passwords_use_scrypt(tenant):
    app, _, data = tenant
    a = visit(app)
    a.post("/account/signup", json={"email": "x@y.io", "password": "password1"})
    rec = json.loads((data / "accounts.json").read_text())["accounts"]["x@y.io"]
    want = hashlib.scrypt(b"password1", salt=bytes.fromhex(rec["salt"]), n=2**14, r=8, p=1,
                          dklen=32).hex()
    assert rec["hash"] == want and rec["ws"] == ws_of(a)


def test_passcode_gate_applies_once_outside(tmp_path):
    app, _, _ = make_tenant(tmp_path, passcode="open-sesame")
    c = TestClient(app, base_url="https://testserver")
    assert c.get("/", follow_redirects=False).status_code == 303
    assert c.get("/health").status_code == 200
    r = c.post("/login", data={"passcode": "open-sesame"}, follow_redirects=False)
    assert r.status_code == 303
    assert c.get("/").status_code == 200
    assert c.get("/files").status_code == 200


def test_body_caps_outside(tenant):
    app, _, _ = tenant
    a = visit(app)
    r = a.post("/chat", content=b"x" * (1024 * 1024 + 10), headers={"content-type": "application/json"})
    assert r.status_code == 413


# ---- caps, cleanup, disk budget ----

def _age(data, ws, days):
    t = time.time() - days * 86400
    os.utime(data / "touch" / ws, (t, t))


def test_workspace_cap_cleans_oldest_anonymous(tmp_path):
    app, mems, data = make_tenant(tmp_path, max_workspaces=2)
    a, b = visit(app, "1.1.1.1"), visit(app, "2.2.2.2")
    wa, wb = ws_of(a), ws_of(b)
    _upload(a)
    a.post("/account/signup", json={"email": "x@y.io", "password": "password1"})
    _upload(b)
    _age(data, wa, 20)  # has an account: kept until 30 days idle
    _age(data, wb, 8)
    c = visit(app, "3.3.3.3")
    assert ws_of(c) not in (wa, wb)
    assert not (data / "ws" / wb).exists() and not (data / "snap" / wb).exists()
    assert mems[wb][-1].cleared >= 1
    assert wb not in app.state.registry.live
    assert (data / "ws" / wa).is_dir()
    # full, nothing old enough to clean -> 503
    d = TestClient(app, base_url="https://testserver", headers={"fly-client-ip": "4.4.4.4"})
    r = d.get("/")
    assert r.status_code == 503 and "Rewind is full right now" in r.text
    assert r.headers["content-type"].startswith("text/html")


def test_recently_used_anonymous_not_cleaned(tmp_path):
    app, _, data = make_tenant(tmp_path, max_workspaces=1)
    a = visit(app)
    _upload(a)
    _age(data, ws_of(a), 6)
    r = TestClient(app, base_url="https://testserver").get("/")
    assert r.status_code == 503
    assert (data / "ws" / ws_of(a)).is_dir()


def test_new_workspace_rate_per_ip(tmp_path):
    app, _, _ = make_tenant(tmp_path, new_per_ip=2)
    visit(app, "8.8.8.8"), visit(app, "8.8.8.8")
    r = TestClient(app, base_url="https://testserver", headers={"fly-client-ip": "8.8.8.8"}).get("/")
    assert r.status_code == 429


def test_disk_budget_refuses_uploads_and_checkpoints(tmp_path):
    app, _, _ = make_tenant(tmp_path, disk_budget=20_000)
    a = visit(app)
    _upload(a, "a.txt", b"x" * 5000)
    r = a.post("/upload", files=[("files", ("b.txt", b"y" * 15000))])
    assert r.status_code == 409 and r.json()["kind"] == "error"
    assert "storage limit" in r.json()["reply"]
    # over budget: a checkpointing action is refused with the same friendly reply
    _upload(a, "c.txt", b"z" * 100)  # small still fits? only if under budget
    inst = app.state.registry.live[ws_of(a)]
    used = app.state.registry.usage(ws_of(a))
    assert used > 5000 * 2  # data + state blob + snapshot blob
    app.state.registry.disk_budget = used - 1
    r = a.post("/chat", json={"message": "save a checkpoint called before"}).json()
    assert r["kind"] == "error" and "storage limit" in r["reply"]
    assert inst is app.state.registry.live[ws_of(a)]


# ---- secret, factory, engine fixes ----

def test_secret_generated_and_persisted(tmp_path, monkeypatch):
    monkeypatch.delenv("REWIND_SECRET", raising=False)
    s1 = tenancy.load_secret(tmp_path)
    assert (tmp_path / "secret").is_file() and len(s1) >= 32
    if os.name == "posix":
        assert (tmp_path / "secret").stat().st_mode & 0o777 == 0o600
    assert tenancy.load_secret(tmp_path) == s1
    monkeypatch.setenv("REWIND_SECRET", "from-env-secret")
    assert tenancy.load_secret(tmp_path) == b"from-env-secret"


def test_create_real_app_is_tenant_app(tmp_path, monkeypatch):
    from rewind.app import create_real_app
    monkeypatch.setenv("REWIND_DATA", str(tmp_path / "d"))
    monkeypatch.delenv("REWIND_SECRET", raising=False)
    app = create_real_app()
    assert hasattr(app.state, "registry")
    assert (tmp_path / "d" / "secret").is_file()


def test_on_restored_failure_still_succeeds(tmp_path, capsys):
    from fakes import FakeSprite, make_deps
    from rewind.app import create_app
    for d in ("inbox", "filed", "journal", "state"):
        (tmp_path / d).mkdir()
    sprite = FakeSprite(tmp_path)
    deps = make_deps(sprite=sprite)

    def boom():
        raise RuntimeError("recycle broke")

    app = create_app(tmp_path, deps, sync_on_start=False, restore_delay=0, on_restored=boom)
    c = TestClient(app)
    c.post("/upload", files=[("files", ("a.txt", b"1"))])
    pts = c.get("/timeline").json()["points"]
    r = c.post("/travel", json={"pos": pts[0]["pos"], "id": pts[0]["id"]}).json()
    assert r["kind"] == "travel"
    assert wait(lambda: sprite.restored)
    assert wait(lambda: c.get("/status").json()["state"] == "idle")
    assert "recycle broke" in capsys.readouterr().err


def test_diff_slot_comes_from_limits():
    from rewind.app import Limits
    from rewind.jobs import Deps
    lim = Limits()
    d = Deps(extract=lambda p: None, memory=None, checkpoint=lambda c: "v1", restore=lambda v: None,
             run_claude=lambda p: "", list_checkpoints=lambda: [])
    lim.apply(d)
    assert d.diff_slot is lim.diff_slot


# ---- fix round 1: cross-site, logout, throttles, reclaim order, scrypt slots ----

def test_cross_site_requests_blocked(tenant):
    app, _, _ = tenant
    a = visit(app)
    r = a.post("/chat", json={"message": "hi"}, headers={"sec-fetch-site": "cross-site"})
    assert r.status_code == 403 and r.json() == {"reply": "Blocked a cross-site request.",
                                                 "kind": "error"}
    r = a.post("/account/logout", json={}, headers={"origin": "https://evil.example"})
    assert r.status_code == 403
    r = a.post("/upload", files=[("files", ("x.txt", b"1"))], headers={"origin": "null"})
    assert r.status_code == 403
    # same origin and same-site are fine; GET is never blocked
    assert a.post("/chat", json={"message": "hi"},
                  headers={"origin": "https://testserver", "sec-fetch-site": "same-origin"}
                  ).status_code == 200
    assert a.get("/files", headers={"sec-fetch-site": "cross-site"}).status_code == 200
    assert a.get("/files").json()["inbox"] == []


def test_account_posts_need_json(tenant):
    app, _, _ = tenant
    a = visit(app)
    r = a.post("/account/signup", data={"email": "x@y.io", "password": "password1"})
    assert r.status_code == 415
    r = a.post("/account/login", content=b'{"email":"x@y.io","password":"password1"}',
               headers={"content-type": "text/plain"})
    assert r.status_code == 415
    assert a.get("/account").json() == {"email": None}


def test_anonymous_logout_refused(tenant):
    app, _, _ = tenant
    a = visit(app)
    ws = ws_of(a)
    r = a.post("/account/logout", json={})
    assert r.status_code == 409
    assert r.json() == {"reply": tenancy.NO_ACCOUNT_LOGOUT, "kind": "error"}
    assert "set-cookie" not in r.headers and ws_of(a) == ws
    a.post("/account/signup", json={"email": "x@y.io", "password": "password1"})
    assert a.post("/account/logout", json={}).status_code == 200


def test_successful_signups_throttled_per_client(tenant):
    app, _, _ = tenant
    for i in range(3):
        c = visit(app, "4.3.2.1")
        assert c.post("/account/signup", json={"email": f"u{i}@y.io", "password": "password1"}
                      ).status_code == 200
    c = visit(app, "4.3.2.1")
    r = c.post("/account/signup", json={"email": "u9@y.io", "password": "password1"})
    assert r.status_code == 429 and r.json()["reply"] == tenancy.TOO_MANY_SIGNUPS


def test_ipv6_throttles_key_by_64(tmp_path):
    app, _, _ = make_tenant(tmp_path, new_per_ip=2)
    visit(app, "2001:db8:1:2::1"), visit(app, "2001:db8:1:2:ffff::9")
    r = TestClient(app, base_url="https://testserver",
                   headers={"fly-client-ip": "2001:db8:1:2:abcd::5"}).get("/")
    assert r.status_code == 429 and "Too many new workspaces" in r.text
    visit(app, "2001:db8:1:3::1")  # another /64 is someone else
    visit(app, "10.0.0.1"), visit(app, "10.0.0.2")  # IPv4: the full address


def test_login_throttle_keys_ipv6_by_64(tenant):
    app, _, _ = tenant
    a = visit(app, "2001:db8:9:9::1")
    for i in range(5):
        a.post("/account/login", json={"email": "x@y.io", "password": "wrong-one"},
               headers={"fly-client-ip": f"2001:db8:9:9::{i + 2}"})
    r = a.post("/account/login", json={"email": "x@y.io", "password": "wrong-one"},
               headers={"fly-client-ip": "2001:db8:9:9:1::77"})
    assert r.status_code == 429


def test_reclaim_order_and_account_after_30_days(tmp_path):
    app, mems, data = make_tenant(tmp_path, max_workspaces=3)
    reg = app.state.registry
    acct, anon, empty = visit(app, "1.0.0.1"), visit(app, "1.0.0.2"), visit(app, "1.0.0.3")
    wacct, wanon, wempty = ws_of(acct), ws_of(anon), ws_of(empty)
    acct.post("/account/signup", json={"email": "old@y.io", "password": "password1"})
    _upload(acct)
    _upload(anon)
    _age(data, wacct, 31)
    _age(data, wanon, 8)
    _age(data, wempty, 0.1)  # never used, idle 2.4 h
    order = [w for _, _, w, _ in reg.candidates(time.time())]
    assert order == [wempty, wanon, wacct]
    visit(app, "1.0.0.4")
    assert not (data / "ws" / wempty).exists() and (data / "ws" / wanon).is_dir()
    visit(app, "1.0.0.5")
    assert not (data / "ws" / wanon).exists() and (data / "ws" / wacct).is_dir()
    visit(app, "1.0.0.6")
    assert not (data / "ws" / wacct).exists()
    assert "old@y.io" not in json.loads((data / "accounts.json").read_text())["accounts"]
    r = acct.post("/account/login", json={"email": "old@y.io", "password": "password1"})
    assert r.status_code == 401
    assert acct.get("/files").status_code == 401  # its cookie no longer opens anything


def test_account_workspace_kept_before_30_days(tmp_path):
    app, _, data = make_tenant(tmp_path, max_workspaces=1)
    a = visit(app)
    a.post("/account/signup", json={"email": "x@y.io", "password": "password1"})
    _age(data, ws_of(a), 29)
    assert TestClient(app, base_url="https://testserver").get("/").status_code == 503


def test_reclaim_skips_busy_or_active_instance(tmp_path):
    app, _, data = make_tenant(tmp_path, max_workspaces=2)
    reg = app.state.registry
    a, b = visit(app, "1.0.0.1"), visit(app, "1.0.0.2")
    wa, wb = ws_of(a), ws_of(b)
    _upload(a)
    _upload(b)
    _age(data, wa, 9)
    _age(data, wb, 8)
    reg.live[wa].app.state.is_busy = lambda: True  # busy: skipped
    reg.live[wb].active += 1                       # a request in flight: skipped
    r = TestClient(app, base_url="https://testserver").get("/")
    assert r.status_code == 503
    assert (data / "ws" / wa).is_dir() and (data / "ws" / wb).is_dir()
    reg.live[wb].active -= 1
    visit(app, "1.0.0.3")
    assert (data / "ws" / wa).is_dir() and not (data / "ws" / wb).exists()


def test_signup_refused_for_workspace_being_deleted(tenant):
    app, _, _ = tenant
    a = visit(app)
    ws = ws_of(a)
    acc = app.state.accounts
    assert acc.signup("x@y.io", "password1", ws, can_bind=lambda: False) == tenancy.NO_WORKSPACE
    assert acc.owner_of(ws) is None
    assert acc.release_ws(ws, None) is True
    acc.signup("x@y.io", "password1", ws)
    assert acc.release_ws(ws, None) is False  # an account appeared: not reclaimed


def test_scrypt_slots_busy(tenant):
    app, _, _ = tenant
    a = visit(app)
    acc = app.state.accounts
    held = 0
    while acc.slots.acquire(blocking=False):
        held += 1
    try:
        assert held == 4
        for path in ("/account/signup", "/account/login"):
            r = a.post(path, json={"email": "x@y.io", "password": "password1"})
            assert r.status_code == 429
            assert r.json()["reply"] == "Lots of sign-ins right now — try again in a moment."
    finally:
        for _ in range(held):
            acc.slots.release()
    assert a.post("/account/signup", json={"email": "x@y.io", "password": "password1"}
                  ).status_code == 200


def test_login_into_vanished_workspace_initialises_it(tenant):
    import shutil as sh
    app, _, data = tenant
    a = visit(app)
    ws = ws_of(a)
    a.post("/account/signup", json={"email": "x@y.io", "password": "password1"})
    app.state.registry.live.pop(ws, None)
    sh.rmtree(data / "ws" / ws)
    b = visit(app, "3.3.3.3")
    assert b.post("/account/login", json={"email": "x@y.io", "password": "password1"}
                  ).status_code == 200
    assert (data / "ws" / ws / "state" / "pos.json").is_file()
    assert any(p["pos"] == 0 for p in b.get("/timeline").json()["points"])


def test_touch_does_not_recreate_deleted_workspace(tenant):
    app, _, data = tenant
    a = visit(app)
    ws = ws_of(a)
    reg = app.state.registry
    reg.delete(ws)
    reg.touch(ws, force=True)
    assert not (data / "touch" / ws).exists()


def test_empty_secret_file_regenerated(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("REWIND_SECRET", raising=False)
    (tmp_path / "secret").write_text("")
    s = tenancy.load_secret(tmp_path)
    assert len(s) >= 32 and (tmp_path / "secret").read_text().strip().encode() == s
    monkeypatch.setenv("REWIND_SECRET", "short")
    assert tenancy.load_secret(tmp_path) == b"short"
    assert "shorter than 32" in capsys.readouterr().err


def test_low_free_disk_refuses_uploads(tmp_path):
    app, _, _ = make_tenant(tmp_path, min_free=10 ** 18)
    a = visit(app)
    r = a.post("/upload", files=[("files", ("x.txt", b"1"))])
    assert r.status_code == 409 and r.json() == {"reply": tenancy.DISK_LOW, "kind": "error"}
    assert a.post("/load-samples").status_code == 409


def test_concurrent_first_requests_build_one_instance(tenant):
    import threading as th
    app, _, _ = tenant
    a = visit(app)
    ws = ws_of(a)
    reg = app.state.registry
    reg.live.clear()
    got = []
    ts = [th.Thread(target=lambda: got.append(reg.acquire(ws))) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len({id(i) for i in got}) == 1 and got[0].active == 6
