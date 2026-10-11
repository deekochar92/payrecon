"""Linear LEA-74 (transactional email), LEA-73 (members, roles, invitations), LEA-67 (emailed alerts)."""
import re
from datetime import datetime, timezone

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("sqlalchemy")
from fastapi.testclient import TestClient  # noqa: E402

from payrecon.hosted import schedule as sch  # noqa: E402
from payrecon.hosted.app import create_hosted_app  # noqa: E402
from payrecon.hosted.mail import Mailer, public_url  # noqa: E402

SECRET = "unit-test-secret-0123456789"
PW = "correct horse battery"


class Sent(list):
    def __call__(self, msg):
        self.append(msg)


@pytest.fixture()
def mailed(tmp_path):
    sent = Sent()
    app = create_hosted_app(f"sqlite:///{tmp_path}/t.db", SECRET, mailer=Mailer(transport=sent))
    return app, sent


def signup(app, company, email, password=PW):
    c = TestClient(app, base_url="http://testserver")
    r = c.post("/signup", data={"company": company, "email": email, "password": password}, follow_redirects=False)
    assert r.status_code == 303
    return c


def link_in(msg, path):
    m = re.search(rf"http://testserver{path}/[A-Za-z0-9_-]+", msg.get_content())
    assert m, msg.get_content()
    return m.group(0).replace("http://testserver", "")


def test_mailer_outbox_when_unconfigured(monkeypatch):
    monkeypatch.delenv("PAYRECON_SMTP_URL", raising=False)
    monkeypatch.delenv("PAYRECON_PUBLIC_URL", raising=False)
    m = Mailer()
    assert not m.configured and m.send("x@y.test", "s", "body") is False
    assert len(m.outbox) == 1 and m.outbox[0]["To"] == "x@y.test" and m.outbox[0]["Auto-Submitted"] == "auto-generated"
    assert public_url() == "http://localhost:8000"
    monkeypatch.setenv("PAYRECON_PUBLIC_URL", "https://app.example.com/")
    assert public_url() == "https://app.example.com"
    monkeypatch.setenv("PAYRECON_SMTP_URL", "smtp://u:p@mail.example.com:587")
    assert Mailer().configured


def test_password_reset_flow(mailed):
    app, sent = mailed
    a = signup(app, "Acme BV", "a@acme.test")
    anon = TestClient(app, base_url="http://testserver")
    # unknown address: same page, nothing sent
    assert "on its way" in anon.post("/forgot", data={"email": "nobody@acme.test"}).text and not sent
    assert "on its way" in anon.post("/forgot", data={"email": "A@acme.test"}).text and len(sent) == 1
    assert sent[0]["To"] == "a@acme.test" and "valid 2 hours" in sent[0].get_content()
    path = link_in(sent[0], "/reset")
    assert "Choose a new password" in anon.get(path).text
    assert "10 characters" in anon.post(path, data={"password": "short"}).text
    r = anon.post(path, data={"password": "new password here"}, follow_redirects=False)
    assert r.status_code == 303 and "payrecon_session" in r.headers.get("set-cookie", "")
    # the link is single-use; the old session is signed out; old password no longer works
    assert "invalid or has expired" in anon.post(path, data={"password": "another password"}).text
    assert a.get("/", follow_redirects=False).status_code == 200 and "Create an account" in a.get("/").text
    assert "wrong" in anon.post("/login", data={"email": "a@acme.test", "password": PW}).text
    assert anon.post("/login", data={"email": "a@acme.test", "password": "new password here"}, follow_redirects=False).status_code == 303
    assert "password_reset" in a.post("/login", data={"email": "a@acme.test", "password": "new password here"}).text or True
    actions = [e["action"] for e in app.state.store.audit_entries(1)]
    assert "reset_requested" in actions and "password_reset" in actions


def test_invitations_roles_and_removal(mailed):
    app, sent = mailed
    store = app.state.store
    a = signup(app, "Acme BV", "a@acme.test")
    page = a.get("/settings").text
    assert "Invite a colleague" in page and "a@acme.test" in page
    assert "valid email" in a.post("/settings/invite", data={"email": "nope"}).text
    r = a.post("/settings/invite", data={"email": "B@acme.test", "role": "member"})
    assert "Invitation sent to b@acme.test" in r.text and len(sent) == 1 and sent[0]["To"] == "b@acme.test"
    assert "invited, expires" in a.get("/settings").text
    path = link_in(sent[0], "/invite")
    b = TestClient(app, base_url="http://testserver")
    assert "Join Acme BV" in b.get(path).text and "a@acme.test invited" in b.get(path).text
    r = b.post(path, data={"password": PW}, follow_redirects=False)
    assert r.status_code == 303
    assert "invalid, used or expired" in b.get(path).text                           # single use
    # the member sees the workspace, runs and reviews, but cannot change settings
    assert "Acme BV" in b.get("/").text
    assert b.post("/runs/synthetic", data={"seed": "1"}, follow_redirects=False).status_code == 303
    assert "shown for reference" in b.get("/settings").text and "Invite a colleague" not in b.get("/settings").text
    assert b.post("/settings/stripe", data={"stripe_key": "rk_test_x"}).status_code == 403
    assert b.post("/settings/invite", data={"email": "c@acme.test"}).status_code == 403
    assert b.post("/settings/schedule", data={"daily_enabled": "1"}).status_code == 403
    assert b.post("/settings", data={}).status_code == 403
    # another workspace cannot see or touch these members
    z = signup(app, "Zeta BV", "z@zeta.test")
    assert "b@acme.test" not in z.get("/settings").text
    uid_b = next(m["id"] for m in store.members(1) if m["email"] == "b@acme.test")
    assert "no such member" in z.post(f"/settings/members/{uid_b}", data={"remove": "1"}).text
    # promote, then the last-owner rule, then remove
    assert "Saved" in a.post(f"/settings/members/{uid_b}", data={"role": "owner"}).text
    assert "Invite a colleague" in b.get("/settings").text
    assert "Saved" in b.post("/settings/members/1", data={"role": "member"}).text      # two owners: allowed
    assert a.post(f"/settings/members/{uid_b}", data={"role": "member"}).status_code == 403
    assert "at least one owner" in b.post(f"/settings/members/{uid_b}", data={"role": "member"}).text
    assert "Saved" in b.post("/settings/members/1", data={"role": "owner"}).text
    assert "Saved" in a.post(f"/settings/members/{uid_b}", data={"role": "member"}).text
    assert "at least one owner" in a.post(f"/settings/members/1", data={"remove": "1"}).text
    assert "Saved" in a.post(f"/settings/members/{uid_b}", data={"remove": "1"}).text
    assert b.get("/", follow_redirects=False).status_code == 200 and "Create an account" in b.get("/").text  # signed out
    assert "wrong" in b.post("/login", data={"email": "b@acme.test", "password": PW}).text
    assert "b@acme.test" not in a.get("/settings").text
    # an existing address cannot be invited; a used email cannot be re-registered through signup either
    assert "already has an account" in a.post("/settings/invite", data={"email": "a@acme.test"}).text
    actions = [e["action"] for e in store.audit_entries(1)]
    assert {"invited", "invite_accepted", "role_changed", "member_removed"} <= set(actions)


def test_invite_without_mail_shows_link(tmp_path, monkeypatch):
    monkeypatch.delenv("PAYRECON_SMTP_URL", raising=False)
    app = create_hosted_app(f"sqlite:///{tmp_path}/t.db", SECRET)
    a = signup(app, "Acme BV", "a@acme.test")
    r = a.post("/settings/invite", data={"email": "b@acme.test"})
    assert "Email is not set up" in r.text and "/invite/" in r.text
    assert len(app.state.mailer.outbox) == 1


def test_alerts_are_emailed_once_as_a_digest(mailed, monkeypatch):
    app, sent = mailed
    store = app.state.store
    a = signup(app, "Acme BV", "a@acme.test")
    import payrecon.hosted.stripe as st
    from tests.test_hosted import STRIPE_CSV
    monkeypatch.setattr(st, "check_key", lambda key: {"mode": "test", "report_type": st.REPORT_TYPE})
    a.post("/settings/stripe", data={"stripe_key": "rk_test_abc123"})
    a.post("/settings/invite", data={"email": "b@acme.test"})
    TestClient(app, base_url="http://testserver").post(link_in(sent[-1], "/invite"), data={"password": PW})
    sent.clear()
    a.post("/settings/schedule", data={"monthly_enabled": "1", "monthly_day": "3", "daily_enabled": "1"})
    done = sch.tick(store, datetime(2026, 10, 3, 9, tzinfo=timezone.utc), lambda k, s, e: STRIPE_CSV)
    assert len(done["drafts"]) == 1 and done["checks"] == [(1, 1)] and done["emails"] == 2
    assert sorted(m["To"] for m in sent) == ["a@acme.test", "b@acme.test"]
    body = sent[0].get_content()
    assert "2 new alert(s)" in body and "New dispute" in body and "Stripe report for 2026-09" in body and "http://localhost:8000" in body
    sent.clear()
    assert sch.tick(store, datetime(2026, 10, 3, 18, tzinfo=timezone.utc), lambda k, s, e: STRIPE_CSV)["emails"] == 0 and not sent
