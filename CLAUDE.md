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

## Code Structure

- `cooks.py`: `CookTracker` alone decides when a cook opens and closes, and reports it as events. It also
  keeps `analytics.CookTotals`, the running figures of the open cook, and rebuilds them from SQLite at start.
- `poller.py`: the poll loop. Keeps only the last hour of readings (`RECENT_SECONDS`), so anything that covers
  a whole cook belongs in `CookTotals`.
- `body_limit.py`: 64 KB limit on request bodies, counted as they arrive. Same module in snapmaker-live.
- `controls.py`: commands to the grill, with audit log. `settings.py`: user settings. `storage.py`: SQL only.
- `alerts.py`: pure alert rules. `contact.py`: lost contact. `notify.py`: Telegram and the alert outbox.
- `static/app.js` loads the last 2 h 15 min first. `loadOlder()` fetches the rest when a chart range needs it.

## Hardware Notes (PB850PS2 / PBL)

- Confirmed hardware: `PB850PS2`, control board `PBL`, `id: "PBL-000000000000"` (made up),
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
  (0.3-1.3 s). Every RPC call is serialized through `GrillPoller.rpc_lock` so
  concurrent browser or control calls never stack up on the grill.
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

## Alerts and Health

- `grill_live/alert_config.py`: the typed alert settings. The API refuses unknown settings and bad values;
  bad stored ones fall back to their defaults at load, so they cannot stop the alerts. A new alert setting
  is added there, plus a checkbox in `static/`.
- Not reaching temperature: `notReachedMinutes` (30) since the cook start or the last set point change,
  with the set point never reached and a heat rate under 1°F per minute.
- The low hopper key holds the fill time, so each fill can alert once per cook.
- A cook whose last reading is over 30 minutes old ends at that reading, also when the grill is off on return.
- Primer: `controls.py` stops it after 60 s, with retries, and at shutdown. Whether the PBL board has its
  own limit is unknown.
- An unreachable grill at startup is not an error: the client connects on a later poll. An unknown model
  still stops the app.

- `grill_live/notify.py`: alerts are written to `alert_log` as `pending` and sent by one background
  worker, which retries with backoff until Telegram accepts or refuses them or they are 12 hours old.
  Pending alerts survive a restart. Never log an httpx error text or URL: it contains the bot token.
- `grill_live/contact.py`: no good reading for `lostContactMinutes` (5) while a cook is open sends "lost
  contact", then a recovery message. The keys contain the time of the last reading, so each loss counts.
- `/healthz` returns 503 when the poll loop has not come round for `idle interval + 120 s`. An
  unreachable grill does not affect it. Docker only marks the container unhealthy, it does not restart it.
- Schema changes go in `storage._migrate()` (`PRAGMA user_version`) and need a test against the old format.
- CSRF check: `Origin` must match `Host`, and `X-Forwarded-Host` is ignored, so a proxy must pass `Host` on.

## Deployment Notes (`wnas2`)

- The grill lives on the Google Wifi subnet (`192.168.86.0/24`). Deploy on `wnas2`,
  which reaches that subnet via `enp3s0`.
- It is a git stack in the wnas2 Dockhand since 2026-12-28: push homelab, then run
  `scripts/deploy-stack.sh grill-live` on wnas2 (see `homelab/CLAUDE.md`).
- Standard container ownership: `PUID=1000`, `PGID=3000`. Persist `/app/data/grill_live.db`
  as a bind mount under `/mnt/pool1/apps/grill-live/data`.
- Auth: configure `API_TOKEN` and/or Cloudflare Access JWT verification
  (`CF_ACCESS_TEAM_DOMAIN` + `CF_ACCESS_AUD`). Never expose unauthenticated write endpoints.
- Alerts: optional Telegram push via `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`.
- Public image hygiene: `.dockerignore` excludes `.env`, `*.db*`, `data/`, `logs/`,
  `settings.json*`, `.git`, and `.venv`. Never build or push Docker Hub images unless
  explicitly asked.
