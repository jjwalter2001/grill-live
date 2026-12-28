"""FastAPI integration tests using SimGrillClient and in-memory SQLite."""

import time

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from grill_live import auth
from grill_live.api import create_app
from grill_live.config import AppConfig
from grill_live.grill.sim_client import SimGrillClient
from grill_live.notify import TelegramNotifier


def _make_client(notifier=None, **cfg_overrides):
    defaults = dict(
        grill_host="demo",
        model="PB850PS2",
        port=8880,
        host="127.0.0.1",
        local_only=True,
        interval=60.0,
        wifi_scan_every=0,
        demo=True,
        db_path=":memory:",
    )
    defaults.update(cfg_overrides)
    cfg = AppConfig(**defaults)
    sim = SimGrillClient(fast=True)
    app = create_app(config=cfg, client=sim, notifier=notifier)
    return app, sim


def test_healthz_and_state_and_controls():
    app, _sim = _make_client()
    with TestClient(app) as tc:
        r = tc.get("/healthz")
        assert r.status_code == 200
        assert r.json()["ok"] is True

        # Wait for initial poll via direct call
        st = tc.get("/api/state").json()
        assert st["capabilities"]["model"] == "PB850PS2"
        assert st["capabilities"]["meat_probes"] == 2
        assert st["capabilities"]["has_lights"] is False
        assert st["sample"]["p3"] is None
        assert st["sample"]["p4"] is None

        # Invalid history query returns 422
        assert tc.get("/api/history?since=notanumber").status_code == 422

        # Valid grill temp change succeeds and logs audit
        assert tc.post("/api/control/grill-temp", json={"temp": 250}).status_code == 200
        # Invalid discrete setpoint rejected with 400
        assert tc.post("/api/control/grill-temp", json={"temp": 227}).status_code == 400

        # Probe targets (P1 native, P2 virtual/app)
        assert tc.post("/api/control/probe-target", json={"probe": 1, "temp": 200}).status_code == 200
        assert tc.post("/api/control/probe-target", json={"probe": 2, "temp": 165}).status_code == 200
        assert tc.post("/api/control/probe-target", json={"probe": 2, "temp": None}).status_code == 200

        # Light rejected on PB850PS2
        assert tc.post("/api/control/light", json={"on": True}).status_code == 400

        # Prime toggle works
        assert tc.post("/api/control/prime", json={"on": True}).status_code == 200

        # Power off requires confirm=true
        assert tc.post("/api/control/power-off", json={"confirm": False}).status_code == 400
        assert tc.post("/api/control/power-off", json={"confirm": True}).status_code == 200

        audit = tc.get("/api/audit").json()
        assert len(audit["commands"]) >= 6

        cooks = tc.get("/api/cooks").json()
        assert len(cooks) >= 1
        cid = cooks[0]["id"]
        patched = tc.patch(f"/api/cooks/{cid}", json={"name": "Weekend ribs", "notes": "225F"})
        assert patched.status_code == 200
        assert patched.json()["name"] == "Weekend ribs"


def test_auth_and_csrf_guards():
    app, _ = _make_client(
        local_only=False,
        host="0.0.0.0",
        api_token="secret-token-123",
    )
    with TestClient(app) as tc:
        # Public health check still works
        assert tc.get("/healthz").status_code == 200

        # Unauthenticated API call rejected
        assert tc.get("/api/state").status_code == 401
        assert tc.post("/api/settings", json={"hopperLbs": 10}).status_code == 401

        # Bearer token succeeds
        headers = {"Authorization": "Bearer secret-token-123"}
        assert tc.get("/api/state", headers=headers).status_code == 200
        assert tc.post("/api/settings", json={"hopperLbs": 15}, headers=headers).status_code == 200

        # Cross-site Origin rejected with 403
        assert (
            tc.post(
                "/api/settings",
                json={"hopperLbs": 15},
                headers={**headers, "Origin": "https://evil.example"},
            ).status_code
            == 403
        )

        # An unverified CF Access header is not enough
        assert (
            tc.get(
                "/api/state",
                headers={
                    "Cf-Access-Jwt-Assertion": "dummy.jwt.value",
                    "Cf-Access-Authenticated-User-Email": "owner@example.com",
                },
            ).status_code
            == 401
        )

        # Login endpoint issues session cookie
        bad = tc.post("/api/auth/login", json={"token": "wrong"})
        assert bad.status_code == 401
        good = tc.post("/api/auth/login", json={"token": "secret-token-123"})
        assert good.status_code == 200
        assert tc.get("/api/state").status_code == 200


API_TOKEN = "secret-token-123"
REMOTE = dict(local_only=False, host="0.0.0.0", api_token=API_TOKEN)


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        # What a browser sends from the dashboard itself, through a TLS proxy and over plain LAN HTTP.
        ({"Host": "grill.example.com", "Origin": "https://grill.example.com", "Sec-Fetch-Site": "same-origin"}, 200),
        ({"Host": "10.0.0.5:8880", "Origin": "http://10.0.0.5:8880"}, 200),
        # Scripts send neither header.
        ({}, 200),
        ({"Sec-Fetch-Site": "same-site"}, 403),
        ({"Sec-Fetch-Site": "cross-site"}, 403),
        ({"Host": "grill.example.com", "Origin": "https://other.example.com"}, 403),
        ({"Host": "grill.example.com", "Origin": "null"}, 403),
        ({"Origin": "https://evil.example", "X-Forwarded-Host": "evil.example"}, 403),
    ],
)
def test_csrf_check(headers, status):
    app, _ = _make_client(**REMOTE)
    with TestClient(app) as tc:
        r = tc.post(
            "/api/settings",
            json={"hopperLbs": 15},
            headers={"Authorization": f"Bearer {API_TOKEN}", **headers},
        )
        assert r.status_code == status


def test_cf_access_jwt_needs_matching_audience_issuer_and_expiry(monkeypatch):
    team, aud = "example-team.cloudflareaccess.com", "app-aud-tag"
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    class FakeJwks:
        def get_signing_key_from_jwt(self, token):
            return type("Key", (), {"key": key.public_key()})

    monkeypatch.setitem(auth._jwks_clients, f"https://{team}/cdn-cgi/access/certs", FakeJwks())
    good = {"aud": [aud], "iss": f"https://{team}", "exp": int(time.time()) + 300, "email": "me@example.com"}

    def status(tc, claims):
        token = jwt.encode(claims, key, algorithm="RS256")
        return tc.get("/api/state", headers={"Cf-Access-Jwt-Assertion": token}).status_code

    # The team domain works with and without a scheme.
    for configured in (team, f"https://{team}/"):
        app, _ = _make_client(**REMOTE, cf_access_team_domain=configured, cf_access_aud=aud)
        with TestClient(app) as tc:
            assert status(tc, good) == 200
            assert status(tc, {**good, "aud": ["another-app"]}) == 401
            assert status(tc, {**good, "iss": "https://other-team.cloudflareaccess.com"}) == 401
            assert status(tc, {k: v for k, v in good.items() if k != "iss"}) == 401
            assert status(tc, {**good, "exp": int(time.time()) - 60}) == 401
            assert status(tc, {k: v for k, v in good.items() if k != "exp"}) == 401


def test_healthz_reports_a_stalled_poll_loop_but_not_an_unreachable_grill():
    app, sim = _make_client(interval=1.0)

    async def unreachable():
        raise ConnectionError("no answer")

    sim.get_state = unreachable
    with TestClient(app) as tc:
        time.sleep(0.1)
        assert tc.get("/api/state").json()["error"] == "ConnectionError: no answer"
        assert tc.get("/healthz").status_code == 200

        app.state.poller._last_beat -= 151
        r = tc.get("/healthz")
        assert r.status_code == 503
        assert r.json()["ok"] is False


def test_alert_test_endpoint_reports_the_reason_without_the_token():
    bot_token = "123456:made-up-token"
    refuse = httpx.MockTransport(lambda _: httpx.Response(401, json={"ok": False, "description": "Unauthorized"}))
    app, _ = _make_client(notifier=TelegramNotifier(bot_token, "42", transport=refuse))
    with TestClient(app) as tc:
        r = tc.post("/api/alerts/test")
        assert r.status_code == 502
        assert r.json()["detail"] == "Telegram returned HTTP 401: Unauthorized"

    app, _ = _make_client(notifier=TelegramNotifier())
    with TestClient(app) as tc:
        assert tc.post("/api/alerts/test").status_code == 400


def test_bad_alert_settings_are_rejected_and_not_saved():
    app, _ = _make_client()
    with TestClient(app) as tc:
        before = tc.get("/api/state").json()["alerts"]["config"]
        bad = tc.post("/api/settings", json={"alertConfig": {"lowHopperLbs": "lots"}})
        assert bad.status_code == 400
        assert "lowHopperLbs" in bad.json()["detail"]
        assert tc.get("/api/state").json()["alerts"]["config"] == before
