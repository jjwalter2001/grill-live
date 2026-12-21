"""Configuration loading from environment variables and CLI flags."""

from __future__ import annotations

import argparse
import os
import socket
from dataclasses import dataclass

from dotenv import load_dotenv


def lan_ip() -> str | None:
    """Return this host's LAN IP address using a non-transmitting UDP connect."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def _bool_env(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class AppConfig:
    grill_host: str = ""
    model: str = "PB850PS2"
    board: str | None = None
    port: int = 8880
    host: str = "0.0.0.0"
    local_only: bool = False
    interval: float = 2.0
    idle_interval: float = 30.0
    idle_temp_f: int = 100
    wifi_scan_every: int = 600
    demo: bool = False
    db_path: str = "data/grill_live.db"
    api_token: str = ""
    trust_cf_access_header: bool = False
    cf_access_team_domain: str = ""
    cf_access_aud: str = ""
    allow_unauthenticated_lan: bool = False
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    phone_url: str | None = None

    @property
    def is_local_only(self) -> bool:
        return self.local_only or self.host in ("127.0.0.1", "localhost")

    @property
    def auth_enabled(self) -> bool:
        return bool(
            self.api_token
            or (self.cf_access_team_domain and self.cf_access_aud)
            or self.trust_cf_access_header
        )

    @property
    def telegram_configured(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_chat_id)

    @classmethod
    def from_env_and_args(cls, argv: list[str] | None = None) -> AppConfig:
        load_dotenv()

        ap = argparse.ArgumentParser(
            prog="grill-live",
            description="Local live dashboard and authenticated control server for Pit Boss Wi-Fi grills.",
        )
        ap.add_argument("--grill", default=None, help="grill IP or hostname")
        ap.add_argument("--model", default=None, help="Pit Boss grill model (default: PB850PS2)")
        ap.add_argument("--board", default=None, help="override control board name")
        ap.add_argument("--port", type=int, default=None, help="HTTP server port (default: 8880)")
        ap.add_argument("--host", default=None, help="bind host address")
        ap.add_argument("--local-only", action="store_true", help="bind to 127.0.0.1 only")
        ap.add_argument("--interval", type=float, default=None, help="poll interval in seconds (default: 2.0)")
        ap.add_argument("--idle-interval", type=float, default=None, help="idle poll interval in seconds (default: 30.0)")
        ap.add_argument("--idle-temp", type=int, default=None, help="cool-down temp threshold in F before idle backoff (default: 100)")
        ap.add_argument("--no-wifi-scan", action="store_true", help="disable 10-minute Wi-Fi signal scans")
        ap.add_argument("--demo", action="store_true", help="run simulated PB850PS2 cook in memory")
        ap.add_argument("--db", default=None, help="path to SQLite database file")
        args = ap.parse_args(argv)

        demo = bool(args.demo or _bool_env("GRILL_DEMO", False))
        local_only = bool(args.local_only or _bool_env("GRILL_LOCAL_ONLY", False))
        port = args.port if args.port is not None else int(os.environ.get("GRILL_PORT", "8880"))
        host = args.host or ("127.0.0.1" if local_only else os.environ.get("GRILL_BIND_HOST", "0.0.0.0"))
        interval = args.interval if args.interval is not None else float(os.environ.get("POLL_INTERVAL", "2.0"))
        interval = max(1.0, interval)
        idle_interval = (
            args.idle_interval
            if args.idle_interval is not None
            else float(os.environ.get("IDLE_POLL_INTERVAL", "30.0"))
        )
        idle_interval = max(5.0, idle_interval)
        idle_temp_f = args.idle_temp if args.idle_temp is not None else int(os.environ.get("IDLE_TEMP_F", "100"))
        wifi_scan_every = 0 if args.no_wifi_scan else int(os.environ.get("WIFI_SCAN_INTERVAL", "600"))
        db_path = args.db or (":memory:" if demo else os.environ.get("GRILL_DB_PATH", "data/grill_live.db"))
        board = args.board or (os.environ.get("GRILL_BOARD") or None)

        phone_url: str | None = None
        if host not in ("127.0.0.1", "localhost"):
            ip = lan_ip() if host == "0.0.0.0" else host
            if ip:
                phone_url = f"http://{ip}:{port}"

        return cls(
            grill_host=args.grill or os.environ.get("GRILL_HOST", ""),
            model=args.model or os.environ.get("GRILL_MODEL", "PB850PS2"),
            board=board,
            port=port,
            host=host,
            local_only=local_only,
            interval=interval,
            idle_interval=idle_interval,
            idle_temp_f=idle_temp_f,
            wifi_scan_every=wifi_scan_every,
            demo=demo,
            db_path=db_path,
            api_token=os.environ.get("API_TOKEN", "").strip(),
            trust_cf_access_header=_bool_env("TRUST_CF_ACCESS_HEADER", False),
            cf_access_team_domain=os.environ.get("CF_ACCESS_TEAM_DOMAIN", "").strip(),
            cf_access_aud=os.environ.get("CF_ACCESS_AUD", "").strip(),
            allow_unauthenticated_lan=_bool_env("ALLOW_UNAUTHENTICATED_LAN", False),
            telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
            phone_url=phone_url,
        )
