"""FastAPI application factory, REST endpoints, and static asset serving."""

from __future__ import annotations

import hmac
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from grill_live import __version__
from grill_live.auth import SESSION_COOKIE, SESSION_TTL_SECONDS, make_session_cookie, verify_auth, verify_csrf
from grill_live.config import AppConfig
from grill_live.controls import GrillControls
from grill_live.cooks import CookTracker
from grill_live.grill.base import GrillClient
from grill_live.grill.pytboss_client import PytbossGrillClient
from grill_live.grill.sim_client import SimGrillClient
from grill_live.notify import AlertOutbox, TelegramNotifier
from grill_live.poller import GrillPoller
from grill_live.storage import Storage

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
MAX_BODY_BYTES = 65536


class LoginRequest(BaseModel):
    token: str = Field(..., min_length=1, max_length=512)


class GrillTempRequest(BaseModel):
    temp: int


class ProbeTargetRequest(BaseModel):
    probe: int = Field(..., ge=1, le=4)
    temp: int | None = None


class PowerOffRequest(BaseModel):
    confirm: bool = False


class ToggleRequest(BaseModel):
    on: bool


class CookPatchRequest(BaseModel):
    name: str | None = Field(default=None, max_length=120)
    notes: str | None = Field(default=None, max_length=2000)


class SettingsPatchRequest(BaseModel):
    hopperLbs: float | None = None
    lbPerAugerHour: float | None = None
    apNames: dict[str, str] | None = None
    softwareTargets: dict[str, int | None] | None = None
    alertConfig: dict[str, Any] | None = None


def create_app(
    config: AppConfig | None = None,
    client: GrillClient | None = None,
    notifier: TelegramNotifier | None = None,
) -> FastAPI:
    cfg = config or AppConfig.from_env_and_args([])

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        storage = Storage(cfg.db_path)
        grill_client: GrillClient
        if client is not None:
            grill_client = client
        elif cfg.demo:
            sim = SimGrillClient()
            tracker = CookTracker(storage)
            for row in sim.generate_initial_history():
                tracker.record(row, model="PB850PS2", board="PBL")
            grill_client = sim
        else:
            if not cfg.grill_host:
                raise RuntimeError("GRILL_HOST or --grill is required when not running in --demo mode")
            grill_client = PytbossGrillClient(
                host=cfg.grill_host,
                model=cfg.model,
                control_board=cfg.board,
            )

        tg = notifier or TelegramNotifier(cfg.telegram_bot_token, cfg.telegram_chat_id)
        await grill_client.start()
        outbox = AlertOutbox(storage, tg)
        outbox.start()
        poller = GrillPoller(cfg, grill_client, storage, outbox)
        poller.start()

        app.state.config = cfg
        app.state.storage = storage
        app.state.client = grill_client
        app.state.poller = poller
        app.state.controls = GrillControls(poller)
        app.state.notifier = tg
        try:
            yield
        finally:
            await poller.stop()
            await outbox.stop()
            await grill_client.stop()
            storage.close()

    app = FastAPI(title="Grill Live", version=__version__, lifespan=lifespan)

    @app.middleware("http")
    async def body_size_limit(request: Request, call_next):
        if request.method in ("POST", "PUT", "PATCH"):
            cl = request.headers.get("content-length")
            if cl:
                try:
                    if int(cl) > MAX_BODY_BYTES:
                        return JSONResponse({"error": "request body too large"}, status_code=413)
                except ValueError:
                    return JSONResponse({"error": "invalid content-length"}, status_code=400)
        resp = await call_next(request)
        if request.url.path.startswith("/api/"):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    def require_auth(request: Request) -> str:
        return verify_auth(request, app.state.config)

    def require_write(request: Request) -> str:
        verify_csrf(request)
        return verify_auth(request, app.state.config)

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        ok = app.state.poller.is_running()
        return JSONResponse({"ok": ok, "version": __version__}, status_code=200 if ok else 503)

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html", media_type="text/html; charset=utf-8")

    @app.post("/api/auth/login")
    async def login(body: LoginRequest, request: Request, response: Response) -> dict[str, Any]:
        verify_csrf(request)
        token = app.state.config.api_token
        if not token:
            raise HTTPException(status_code=400, detail="API_TOKEN is not configured")
        if not hmac.compare_digest(body.token.strip(), token):
            raise HTTPException(status_code=401, detail="Invalid token")
        cookie_val = make_session_cookie(token)
        response.set_cookie(
            key=SESSION_COOKIE,
            value=cookie_val,
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https" or request.headers.get("X-Forwarded-Proto") == "https",
        )
        return {"ok": True}

    @app.post("/api/auth/logout")
    async def logout(request: Request, response: Response) -> dict[str, Any]:
        verify_csrf(request)
        response.delete_cookie(SESSION_COOKIE)
        return {"ok": True}

    @app.get("/api/state")
    async def get_state(actor: str = Depends(require_auth)) -> dict[str, Any]:
        return app.state.poller.build_state_payload(actor=actor)

    @app.get("/api/history")
    async def get_history(
        cook_id: int | None = Query(default=None),
        since: float = Query(default=0.0, ge=0.0),
        until: float | None = Query(default=None, ge=0.0),
        actor: str = Depends(require_auth),
    ) -> list[dict[str, Any]]:
        _ = actor
        return app.state.storage.get_readings(cook_id=cook_id, since=since, until=until)

    @app.get("/api/cooks")
    async def list_cooks(
        limit: int = Query(default=50, ge=1, le=200),
        actor: str = Depends(require_auth),
    ) -> list[dict[str, Any]]:
        _ = actor
        return app.state.storage.list_cooks(limit=limit)

    @app.patch("/api/cooks/{cook_id}")
    async def patch_cook(
        cook_id: int,
        body: CookPatchRequest,
        actor: str = Depends(require_write),
    ) -> dict[str, Any]:
        _ = actor
        updated = app.state.storage.update_cook(cook_id, name=body.name, notes=body.notes)
        if not updated:
            raise HTTPException(status_code=404, detail="Cook not found")
        return updated

    @app.get("/api/raw")
    async def get_raw(actor: str = Depends(require_auth)) -> dict[str, Any]:
        _ = actor
        poller: GrillPoller = app.state.poller
        info = poller.latest.get("info") or {}
        return {
            "board": info.get("board"),
            "model": info.get("model"),
            "firmware": info.get("pbFirmware"),
            "capabilities": app.state.client.capabilities(poller.fahrenheit).to_dict(),
            "frames": app.state.client.last_raw,
            "decoded": poller.latest.get("sample"),
        }

    @app.get("/api/audit")
    async def get_audit(
        limit: int = Query(default=50, ge=1, le=200),
        actor: str = Depends(require_auth),
    ) -> dict[str, Any]:
        _ = actor
        return {
            "commands": app.state.storage.list_command_audit(limit=limit),
            "alerts": app.state.storage.list_alerts(limit=limit),
        }

    @app.post("/api/settings")
    async def post_settings(
        body: SettingsPatchRequest,
        actor: str = Depends(require_write),
    ) -> dict[str, Any]:
        _ = actor
        try:
            app.state.poller.settings.update(body.model_dump(exclude_unset=True))
            return {"ok": True}
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/control/grill-temp")
    async def control_grill_temp(
        body: GrillTempRequest,
        actor: str = Depends(require_write),
    ) -> dict[str, Any]:
        try:
            applied = await app.state.controls.set_grill_temp(body.temp, actor=actor)
            return {"ok": True, "temp": applied}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/control/probe-target")
    async def control_probe_target(
        body: ProbeTargetRequest,
        actor: str = Depends(require_write),
    ) -> dict[str, Any]:
        try:
            result = await app.state.controls.set_probe_target(body.probe, body.temp, actor=actor)
            return {"ok": True, **result}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/control/power-off")
    async def control_power_off(
        body: PowerOffRequest,
        actor: str = Depends(require_write),
    ) -> dict[str, Any]:
        if not body.confirm:
            raise HTTPException(status_code=400, detail="Confirmation required to turn off the grill")
        try:
            await app.state.controls.power_off(actor=actor)
            return {"ok": True}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/control/prime")
    async def control_prime(
        body: ToggleRequest,
        actor: str = Depends(require_write),
    ) -> dict[str, Any]:
        try:
            await app.state.controls.set_prime(body.on, actor=actor)
            return {"ok": True, "on": body.on}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/control/light")
    async def control_light(
        body: ToggleRequest,
        actor: str = Depends(require_write),
    ) -> dict[str, Any]:
        try:
            await app.state.controls.set_light(body.on, actor=actor)
            return {"ok": True, "on": body.on}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/alerts/test")
    async def test_alert(actor: str = Depends(require_write)) -> dict[str, Any]:
        _ = actor
        tg: TelegramNotifier = app.state.notifier
        result = await tg.send("Grill Live test alert: Telegram notifications are working.")
        if not result.ok:
            raise HTTPException(status_code=502 if tg.configured else 400, detail=result.error)
        return {"ok": True}

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    return app
