"""CLI entrypoint for Grill Live."""

from __future__ import annotations

import uvicorn

from grill_live.api import create_app
from grill_live.config import AppConfig


def main(argv: list[str] | None = None) -> None:
    cfg = AppConfig.from_env_and_args(argv)
    if not cfg.demo and not cfg.grill_host:
        raise SystemExit(
            "No grill host configured. Pass --grill <ip> (or set GRILL_HOST), or run with --demo."
        )

    app = create_app(config=cfg)

    print(f"\nGrill Live is running (model: {cfg.model}, grill: {'demo' if cfg.demo else cfg.grill_host})\n", flush=True)
    print(f"  On this computer:  http://localhost:{cfg.port}", flush=True)
    if not cfg.is_local_only and not cfg.auth_enabled:
        print(
            "  WARNING: Bound to network with no API_TOKEN or Cloudflare Access configured. "
            "Write/control endpoints will return HTTP 401.\n",
            flush=True,
        )

    uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="info")


if __name__ == "__main__":
    main()
