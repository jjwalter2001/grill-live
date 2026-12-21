"""FastAPI integration tests using SimGrillClient and in-memory SQLite."""

from fastapi.testclient import TestClient

from grill_live.api import create_app
from grill_live.config import AppConfig
from grill_live.grill.sim_client import SimGrillClient


def _make_client(**cfg_overrides):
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
    app = create_app(config=cfg, client=sim)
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
        trust_cf_access_header=True,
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

        # Trusted CF Access header works
        assert (
            tc.get(
                "/api/state",
                headers={
                    "Cf-Access-Jwt-Assertion": "dummy.jwt.value",
                    "Cf-Access-Authenticated-User-Email": "walter@example.com",
                },
            ).status_code
            == 200
        )

        # Login endpoint issues session cookie
        bad = tc.post("/api/auth/login", json={"token": "wrong"})
        assert bad.status_code == 401
        good = tc.post("/api/auth/login", json={"token": "secret-token-123"})
        assert good.status_code == 200
        assert tc.get("/api/state").status_code == 200
