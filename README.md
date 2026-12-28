# Grill Live

**A self-hosted dashboard, remote control and alerting server for Pit Boss Wi-Fi pellet grills.** It talks to the grill directly over your home network, keeps every cook in a SQLite database, and can message you on Telegram when something needs attention.

![Grill Live dashboard](docs/desktop.png)

> Unofficial community project. Not affiliated with or endorsed by Dansons or Pit Boss.

This is a fork of [ItsFlipppp/grill-live](https://github.com/ItsFlipppp/grill-live), which is a read-only dashboard with no dependencies. The dashboard design and most of its statistics come from there, and so do the screenshots on this page, which do not show the controls yet. This fork replaced the server: it uses the [pytboss](https://github.com/dknowles2/pytboss) library, and adds grill controls, sign-in, cook history and Telegram alerts. It is not a drop-in replacement for the original.

## What you get

- **Live view:** grill temperature with heat rate and time to the set temperature, meat probes with estimated done times, and the state of the fan, auger, igniter and primer
- **Controls:** set temperature, probe targets, primer motor, light (on grills that have one) and power off
- **Chart:** the last 15 minutes, 1 hour, 4 hours or the whole cook, with a strip that shows every pellet feed. Past cooks can be picked from a menu, named and annotated
- **Cook figures:** cook time, preheat time, peak, holding accuracy, time in zone, lid openings
- **Pellets:** burn rate, pounds used and a hopper countdown
- **Heat demand:** how hard the auger works compared with its normal pace at this set temperature. It shows heat loss from an open lid, cold food or wind before the temperature does
- **Alerts:** Telegram messages, see [below](#alerts)
- **Themes:** Ember, Daylight, Midnight, Hickory and Smoke, or match the device's light or dark mode

<img src="docs/phone.png" alt="Grill Live on a phone" width="300">

![Ember, Daylight, Midnight, Hickory and Smoke themes](docs/themes.png)

## Requirements

- Python 3.12 or newer and [uv](https://docs.astral.sh/uv/), or Docker
- A Pit Boss grill that answers RPC requests over HTTP on your network, and its IP address. There is no network search
- The grill's model name as pytboss knows it, for example `PB850PS2`

Only the **PB850PS2** (control board PBL) has been tested. Other models in [pytboss's list](https://github.com/dknowles2/pytboss) should work if their Wi-Fi module serves HTTP, which not all of them do. Grills with a password set are not supported.

## Quick start

To look around without a grill:

```bash
git clone https://github.com/jjwalter2001/grill-live.git
cd grill-live
uv sync
uv run grill-live --demo --local-only
```

Then open **http://localhost:8880**. The demo is a simulated cook held in memory.

With a real grill, on this computer only:

```bash
uv run grill-live --grill 192.168.1.50 --model PB850PS2 --local-only
```

To open it from your phone as well, copy `.env.example` to `.env`, set `GRILL_HOST`, `GRILL_MODEL` and `API_TOKEN` (any long random string), and run `uv run grill-live`. Browse to port 8880 of that computer and sign in with the token. Without `--local-only`, the app refuses every request until some form of [authentication](#authentication) is set up.

The grill must be reachable when the app starts, otherwise the app exits. After that it copes with the grill coming and going.

## Configuration

Settings come from environment variables or a `.env` file in the project folder. A command line option wins over the variable.

| Variable | Option | Default | Meaning |
|---|---|---|---|
| `GRILL_HOST` | `--grill` | none, required | Grill IP address or hostname |
| `GRILL_MODEL` | `--model` | `PB850PS2` | Grill model |
| `GRILL_BOARD` | `--board` | from the model | Control board, for models sold with more than one |
| `GRILL_PORT` | `--port` | `8880` | Port of the dashboard |
| `GRILL_BIND_HOST` | `--host` | `0.0.0.0` | Address to listen on |
| `GRILL_LOCAL_ONLY` | `--local-only` | off | Listen on 127.0.0.1 only. No sign-in is needed unless authentication is configured |
| `GRILL_DB_PATH` | `--db` | `data/grill_live.db` | SQLite database file |
| `POLL_INTERVAL` | `--interval` | `2.0` | Seconds between readings (at least 1). The grill refreshes every 2 seconds |
| `IDLE_POLL_INTERVAL` | `--idle-interval` | `30.0` | Seconds between readings while the grill is off and cold (at least 5) |
| `IDLE_TEMP_F` | `--idle-temp` | `100` | Below this temperature (°F), with the fan off, a grill that is off counts as cold |
| `WIFI_SCAN_INTERVAL` | `--no-wifi-scan` | `600` | Seconds between Wi-Fi signal scans. `0` or the option turns them off |
| `GRILL_DEMO` | `--demo` | off | Simulated cook |
| `API_TOKEN` | | none | Token for signing in and for scripts |
| `CF_ACCESS_TEAM_DOMAIN` | | none | Cloudflare Access team domain, such as `example.cloudflareaccess.com` |
| `CF_ACCESS_AUD` | | none | Audience tag of the Cloudflare Access application |
| `ALLOW_UNAUTHENTICATED_LAN` | | off | Let anyone who can reach the port view, but not control |
| `TELEGRAM_BOT_TOKEN` | | none | Telegram bot token |
| `TELEGRAM_CHAT_ID` | | none | Telegram chat that receives the alerts |

Pellet calibration, hopper fill, probe targets and alert choices are set on the dashboard and stored in the database.

## Authentication

Anyone who can use the controls can change the temperature of a fire or turn it off, so set this up before the port is reachable by others. Either of these is enough, and they can be combined:

- **`API_TOKEN`:** the dashboard asks for the token once and keeps a signed session cookie for 30 days. Scripts send `Authorization: Bearer <token>`.
- **Cloudflare Access:** with `CF_ACCESS_TEAM_DOMAIN` and `CF_ACCESS_AUD` set, the app verifies the signature, audience, issuer and expiry of the token that Cloudflare adds to each request.

Requests that change something are also checked for their origin: a browser request must come from the dashboard's own host name. A reverse proxy in front of the app therefore has to pass the original `Host` header on. Cloudflare Tunnel does so by default.

The grill itself has **no authentication** on your network. Anything on the same Wi-Fi can read it and send it commands without this app. Consider a separate Wi-Fi network for it that the machine running Grill Live can reach.

## Controls

- **Set temperature** offers only the steps the grill accepts, and only while the grill is on.
- **Probe targets** are stored by the app, which uses them for the estimates and alerts. While the grill is on they are also sent to it.
- **Prime auger** runs the auger until you press **Stop prime**, at most 60 seconds. Press it again for a longer prime. If the app is killed while priming, nothing stops the auger, so check it.
- **Turn off grill** starts the normal shutdown with its cool-down. The app cannot switch a grill on.

Every command is recorded with its time and result. `GET /api/audit` returns the latest commands and alerts.

## Alerts

Create a bot with Telegram's @BotFather, set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`, restart, and use **Alerts > Send test message** on the dashboard. Each kind can be turned off there.

| Alert | Sent when |
|---|---|
| Hardware errors | The grill reports an error, such as a failed igniter or no pellets |
| Preheat reached | The set temperature is first reached |
| Not reaching temperature | The set temperature is not reached within 30 minutes and the grill is not climbing, such as after a failed ignition. Changing the set temperature restarts the 30 minutes |
| Probe target reached | A probe reaches its target |
| Low hopper | The estimate drops to the threshold (2 lb by default) |
| Possible flameout | The grill stays 25°F below where it should be for 5 minutes. After you raise the set temperature it gets 30 minutes to climb |
| Cook complete | The grill is switched off. Gives the duration, peak and pellets used |
| Lost contact | No reading for 5 minutes during a cook, for example after a power cut or lost Wi-Fi. A second message follows when the grill is back |

Most alerts are sent once per cook. Lost contact is sent for each loss, and low hopper again after each **Filled hopper**. If Telegram cannot be reached, the app keeps trying for up to 12 hours, also after a restart, and says in the message how late it is.

The app cannot report its own absence. If it might stop unnoticed, watch `/healthz` from outside.

## Pellet estimates

The grill does not weigh pellets. The app times the auger and multiplies by a feed rate, 4 lb per hour of auger running by default.

- **Filled hopper:** enter how many pounds are in the hopper to start the countdown.
- **Calibrate:** after a cook, divide the pounds you really used by the auger run time in hours, and enter the result.

## Docker

```bash
docker build -t grill-live .
mkdir -p data && sudo chown 1000:3000 data
docker run -d --name grill-live --restart unless-stopped \
  -p 8880:8880 --env-file .env -v "$PWD/data:/app/data" grill-live
```

- The container runs as user 1000, group 3000, which needs write access to the data folder.
- It always listens on port 8880 inside. `GRILL_PORT` and `GRILL_BIND_HOST` have no effect there; change the `-p` mapping instead.
- Do not set `GRILL_LOCAL_ONLY` in a container. It turns off the sign-in check, while the port stays open to the network.
- Docker's `--env-file` keeps quotes as part of the value, so leave them out.

If the grill cannot be reached when the container starts, the app exits and the restart policy tries again. No alerts are sent until it is up.

The health check calls `/healthz`, which needs no sign-in. It fails when the app has stopped polling, not when the grill is off or unreachable. Docker marks the container unhealthy but does not restart it.

## Cook history and upgrades

A cook starts with the first reading of a grill that is on, and ends after three readings in a row of a grill that is off, or when readings stop for more than 30 minutes and the grill is on again afterwards. Readings continue until the grill has cooled down.

The database is upgraded automatically when a new version starts. Back up the data folder (all files named `grill_live.db*`, with the app stopped) before an upgrade.

## How it works

The Wi-Fi module in these grills is an ESP32 running Mongoose OS. It sits on a serial line to the grill's controller and answers JSON-RPC requests on port 80. The app asks for the state every 2 seconds, and never sends two requests at once, because the module has little memory and needs 0.3 to 2 seconds per answer. Port scans or rapid requests can reboot it. The grill keeps cooking when that happens.

**Why the temperature sits on the set point:** while the grill holds near its set temperature, the controller reports exactly the set temperature. Small swings and the start of a lid opening never show. The auger still reacts to the real temperature, which is what Heat demand watches.

If readings look wrong, `/api/raw` shows the latest reply as pytboss decoded it.

## Privacy

Readings, settings and the command log stay in your database. The app itself contacts only the grill, Telegram if you set it up, and Cloudflare for its public keys if you use Access. The page loads two fonts from Google Fonts. `/api/state` and the page footer show the grill's ID and Wi-Fi name, so check screenshots before you share them.

## Development

```bash
uv sync
uv run pytest
```

The tests use a simulated grill and a fake Telegram, and need no network. `CLAUDE.md` describes the hardware quirks and the structure of the code.

## Credits and license

- [Grill Live](https://github.com/ItsFlipppp/grill-live) by ItsFlip, the project this is forked from
- [pytboss](https://github.com/dknowles2/pytboss) by David Knowles (Apache-2.0), for the grill protocol and the model data

MIT, see [LICENSE](LICENSE). Pit Boss is a trademark of Dansons Inc.
