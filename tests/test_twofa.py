"""Linear LEA-75: TOTP second factor, recovery codes, login rate limiting, sessions, workspace policy."""
import re

import pytest

from payrecon.hosted import auth

PW = "correct horse battery"


def test_totp_matches_rfc6238_vectors_and_rejects_replay():
    # RFC 6238 appendix B, SHA-1, secret "12345678901234567890" (base32 GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ), 8 digits truncated to 6
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    assert auth.totp_code(secret, at=59) == "287082"[-6:] and auth.totp_code(secret, at=1111111109) == "081804"
    assert auth.totp_code(secret, at=1234567890) == "005924"[-6:] or auth.totp_code(secret, at=1234567890) == "005924"
    now = 1111111109
    code = auth.totp_code(secret, at=now)
    counter = auth.totp_verify(secret, code, None, at=now)
    assert counter == now // 30
    assert auth.totp_verify(secret, code, counter, at=now) is None, "a used code is refused"
    assert auth.totp_verify(secret, auth.totp_code(secret, at=now - 30), None, at=now) == now // 30 - 1, "one step of drift"
    assert auth.totp_verify(secret, "000000", None, at=now) is None
    assert auth.otpauth_uri(secret, "a@b.test").startswith("otpauth://totp/payrecon:a%40b.test?secret=GEZD")
    rl = auth.RateLimit(limit=3, window_seconds=60)
    for t in (0, 1, 2):
        assert not rl.blocked("k", at=t)
        rl.failed("k", at=t)
    assert rl.blocked("k", at=3) and not rl.blocked("other", at=3) and not rl.blocked("k", at=100)


@pytest.fixture()
def hosted(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from payrecon.hosted.app import create_hosted_app
    app = create_hosted_app(f"sqlite:///{tmp_path}/t.db", "unit-test-secret-0123456789")
    c = TestClient(app, base_url="http://testserver")
    c.post("/signup", data={"company": "Acme BV", "email": "a@acme.test", "password": PW}, follow_redirects=False)
    return app, c


def test_enable_login_with_code_recovery_and_disable(hosted):
    app, c = hosted
    store = app.state.store
    assert "Set up</button>" in c.get("/account/2fa").text
    page = c.post("/account/2fa/begin").text
    secret = re.search(r"letter-spacing:2px[^>]*>([A-Z2-7]+)<", page).group(1)
    assert store.totp_secret(store.user_by_id(1)) == secret and not store.totp_enabled(1)
    assert "did not match" in c.post("/account/2fa/enable", data={"code": "000000"}).text
    page = c.post("/account/2fa/enable", data={"code": auth.totp_code(secret)}).text
    assert "Recovery codes" in page
    codes = re.findall(r"([0-9a-f]{4}-[0-9a-f]{4})<br>", page)
    assert len(codes) == 8 and store.totp_enabled(1)
    # sign in again: password, then the code
    c.post("/logout")
    r = c.post("/login", data={"email": "a@acme.test", "password": PW}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login/2fa" and "payrecon_2fa" in r.headers.get("set-cookie", "")
    assert "authenticator app" in c.get("/login/2fa").text
    assert "not valid" in c.post("/login/2fa", data={"code": "123456"}).text
    code = auth.totp_code(secret, offset=1)        # a code the enable step has not consumed
    r = c.post("/login/2fa", data={"code": code}, follow_redirects=False)
    assert r.status_code == 303 and "Acme BV" in c.get("/").text
    assert any(e["action"] == "login" and e["details"].get("how") == "password+totp" for e in store.audit_entries(1))
    # replay of the same code is refused; a recovery code works once
    c.post("/logout")
    c.post("/login", data={"email": "a@acme.test", "password": PW})
    assert "not valid" in c.post("/login/2fa", data={"code": code}).text
    assert c.post("/login/2fa", data={"code": codes[0].upper()}, follow_redirects=False).status_code == 303
    c.post("/logout")
    c.post("/login", data={"email": "a@acme.test", "password": PW})
    assert "not valid" in c.post("/login/2fa", data={"code": codes[0]}).text
    assert c.post("/login/2fa", data={"code": codes[1]}, follow_redirects=False).status_code == 303
    # sessions: two live ones, sign out everywhere else keeps this one
    from fastapi.testclient import TestClient
    other = TestClient(app, base_url="http://testserver")
    other.post("/login", data={"email": "a@acme.test", "password": PW})
    other.post("/login/2fa", data={"code": codes[2]})
    assert "Acme BV" in other.get("/").text
    page = c.get("/account/2fa").text
    assert page.count("<tr><td>") >= 2 and "this one" in page
    assert "Signed out 1 other session" in c.post("/account/sessions/end").text
    assert "Create an account" in other.get("/").text and "Acme BV" in c.get("/").text
    # disable needs the password
    assert "did not match" in c.post("/account/2fa/disable", data={"password": "nope nope nope"}).text
    assert "is off" in c.post("/account/2fa/disable", data={"password": PW}).text and not store.totp_enabled(1)


def test_rate_limit_and_workspace_policy(hosted):
    app, c = hosted
    store = app.state.store
    from fastapi.testclient import TestClient
    x = TestClient(app, base_url="http://testserver")
    for _ in range(5):
        assert "wrong" in x.post("/login", data={"email": "a@acme.test", "password": "bad password!"}).text
    assert "Too many failed attempts" in x.post("/login", data={"email": "a@acme.test", "password": PW}).text
    y = TestClient(app, base_url="http://testserver", headers={"x-forwarded-for": "10.9.8.7"})
    assert y.post("/login", data={"email": "a@acme.test", "password": PW}, follow_redirects=False).status_code == 303, "another client is not blocked"
    # policy: owner must have 2FA first; then a member without it is sent to setup
    assert "on your own account first" in c.post("/settings/policy", data={"require_2fa": "1"}).text
    secret = re.search(r"letter-spacing:2px[^>]*>([A-Z2-7]+)<", c.post("/account/2fa/begin").text).group(1)
    c.post("/account/2fa/enable", data={"code": auth.totp_code(secret)})
    assert "Saved" in c.post("/settings/policy", data={"require_2fa": "1"}).text and store.policy(1) == {"require_2fa": True}
    assert "workspace requires" in c.post("/account/2fa/disable", data={"password": PW}).text
    link = re.search(r"/invite/[A-Za-z0-9_-]+", c.post("/settings/invite", data={"email": "m@acme.test"}).text).group(0)
    m = TestClient(app, base_url="http://testserver")
    m.post(link, data={"password": PW})
    r = m.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/account/2fa?required=1"
    assert "requires two-factor" in m.get("/account/2fa?required=1").text
    assert m.get("/settings", follow_redirects=False).status_code == 303
    s2 = re.search(r"letter-spacing:2px[^>]*>([A-Z2-7]+)<", m.post("/account/2fa/begin").text).group(1)
    m.post("/account/2fa/enable", data={"code": auth.totp_code(s2)})
    assert m.get("/", follow_redirects=False).status_code == 200
