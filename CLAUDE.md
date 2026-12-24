# CLAUDE.md: grill-live

Local live dashboard and authenticated control server for Pit Boss Wi-Fi pellet grills,
backed by `pytboss`, FastAPI, SQLite cook history, and optional Telegram alerts.

## Versioning & Conventions

- Version source of truth is `VERSION` at the repo root (`0.x` until promoted to `1.0.0`).
- Keep commits modular and tag `v<version>` when releasing.
- Use `uv` for Python environment and commands. Never use `pip install` directly.

## Common Commands

```powershell
uv sync                          # install runtime and dev dependencies into .venv
uv run pytest -v                 # run full unit and API test suite
uv run grill-live --demo         # simulated PB850PS2 cook (in-memory SQLite)
uv run grill-live --grill 192.168.86.50 --model PB850PS2 --local-only
uv run python server.py --demo   # thin shim calling grill_live.cli:main
```

## Hardware Notes (PB850PS2 / PBL)

- Confirmed hardware: `PB850PS2`, control board `PBL`, `id: "PBL-943CC6886E94"`,
  `app: "Lowes"`, firmware `0.5.7`, Mongoose OS `2.17.0`.
- Probes: 2 meat probes (`p1`, `p2`). Slots `p3` and `p4` report `000` instead of `960`
  and are sanitized to `None` in `PytbossGrillClient.get_state()`.
- Probe targets: `p1` has a native MCU target command (`set-probe-1-temperature`). `p2`
  uses virtual data (`PB.SetVirtualData`, only accepted while the grill is ON) plus
  app-side persistence in SQLite for reliable alerts and UI display.
- Lights: `has_lights=False` on `PB850PS2` (light controls are hidden in UI and rejected
  by the API with HTTP 400).
- Valid grill temperature setpoints (°F): `180, 190, 200, 210, 220, 230, 240, 250, 260,
  270, 280, 290, 300, 325, 350, 375, 400, 450, 500`.
- No remote ignition / power-on command is exposed.

## ESP32 Constraints

- The grill's ESP32 Wi-Fi module has roughly 55-60 KB free RAM and answers RPCs slowly
  (0.3-1.3 s). Every RPC call in `grill_live/poller.py` is serialized through a single
  `asyncio.Lock` so concurrent browser or control calls never stack up on the grill.
- Immediately after `PB.SendMCUCommand`, the grill firmware blanks `sc_11`/`sc_12` for
  one cycle. `PytbossGrillClient.get_state()` returns `None` on empty payloads so the
  poller preserves the last good state.
- Do not poll the grill simultaneously with `ha-pitboss` over local HTTP at short intervals.
- Idle backoff: after the grill turns off, polling stays at `POLL_INTERVAL` (2 s) and keeps recording the cool-down curve under the just-closed cook while the fan is running or grill temp is at/above `IDLE_TEMP_F` (100°F / 37.8°C). Once cold and idle, polling backs off to `IDLE_POLL_INTERVAL` (30 s), Wi-Fi scans pause, and idle SQLite writes stop until the grill turns back on.
- ESP32 `uptime` reflects power-on/standby time, NOT cook start time. Cook start and
  preheat are tracked solely from observed readings and SQLite cook sessions.

## Flameout Alert

- Fires when the grill sits `flameoutDrop` (25°F) below its reference temp for `flameoutMinutes` (5).
- After a set point change the reference is the last set point actually reached (`heldSet`), until the
  new one is reached or `flameoutWarmupMinutes` (30) pass. The grill climbs slowly: on 2026-12-23 it was
  still at 251°F seven minutes after a 250 to 300 raise.
- Each alert key is sent once per cook, so a second flameout in the same cook is silent.

## Deployment Notes (`wnas2`)

- The grill lives on the Google Wifi subnet (`192.168.86.0/24`). Deploy on `wnas2`,
  which reaches that subnet via `enp3s0`.
- Standard container ownership: `PUID=1000`, `PGID=3000`. Persist `/app/data/grill_live.db`
  as a bind mount under `/mnt/pool1/apps/grill-live/data`.
- Auth: configure `API_TOKEN` and/or Cloudflare Access JWT verification
  (`CF_ACCESS_TEAM_DOMAIN` + `CF_ACCESS_AUD`). Never expose unauthenticated write endpoints.
- Alerts: optional Telegram push via `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`.
- Public image hygiene: `.dockerignore` excludes `.env`, `*.db*`, `data/`, `logs/`,
  `settings.json*`, `.git`, and `.venv`. Never build or push Docker Hub images unless
  explicitly asked.
