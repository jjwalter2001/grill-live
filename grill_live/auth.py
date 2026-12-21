"""Authentication (Bearer token, signed session cookie, Cloudflare Access JWT) and CSRF guards."""

from __future__ import annotations

import hashlib
import hmac
import logging
import time
from urllib.parse import urlparse

import jwt
from fastapi import HTTPException, Request

from grill_live.config import AppConfig

logger = logging.getLogger(__name__)

SESSION_COOKIE = "grill_session"
SESSION_TTL_SECONDS = 30 * 24 * 3600

_jwks_clients: dict[str, jwt.PyJWKClient] = {}


def make_session_cookie(api_token: str, now: float | None = None) -> str:
    ts = str(int(now if now is not None else time.time()))
    sig = hmac.new(api_token.encode("utf-8"), ts.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{ts}.{sig}"


def verify_session_cookie(cookie: str, api_token: str, now: float | None = None) -> bool:
    if not cookie or not api_token or "." not in cookie:
        return False
    ts_str, sig = cookie.split(".", 1)
    try:
        ts = int(ts_str)
    except ValueError:
        return False
    cur = now if now is not None else time.time()
    if ts > cur + 300 or cur - ts > SESSION_TTL_SECONDS:
        return False
    expected = hmac.new(api_token.encode("utf-8"), ts_str.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def verify_csrf(request: Request) -> None:
    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return
    sec_fetch = request.headers.get("Sec-Fetch-Site", "").lower()
    if sec_fetch == "cross-site":
        raise HTTPException(status_code=403, detail="Cross-site request blocked")
    origin = request.headers.get("Origin")
    if origin:
        origin_host = urlparse(origin).netloc.lower()
        req_host = (request.headers.get("X-Forwarded-Host") or request.headers.get("Host") or "").split(",")[0].strip().lower()
        if origin_host and req_host and origin_host != req_host:
            raise HTTPException(status_code=403, detail="Origin mismatch")


def _verify_cf_jwt(token: str, team_domain: str, aud: str) -> str | None:
    domain = team_domain.strip().removeprefix("https://").removeprefix("http://").rstrip("/")
    certs_url = f"https://{domain}/cdn-cgi/access/certs"
    client = _jwks_clients.get(certs_url)
    if client is None:
        client = jwt.PyJWKClient(certs_url, cache_keys=True)
        _jwks_clients[certs_url] = client
    try:
        signing_key = client.get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            audience=aud,
        )
        return str(claims.get("email") or "cf-access")
    except Exception as exc:
        logger.warning("Cloudflare Access JWT verification failed: %s", exc)
        return None


def verify_auth(request: Request, config: AppConfig) -> str:
    """Return actor string if authorized, or raise HTTP 401."""
    is_write = request.method in ("POST", "PUT", "PATCH", "DELETE")

    # Local-only mode with no configured auth allows direct local access.
    if config.is_local_only and not config.auth_enabled:
        return "local"

    # 1. API token (Bearer header or signed session cookie)
    if config.api_token:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            candidate = auth_header[7:].strip()
            if hmac.compare_digest(candidate, config.api_token):
                return "token"
        cookie = request.cookies.get(SESSION_COOKIE, "")
        if verify_session_cookie(cookie, config.api_token):
            return "token"

    # 2. Cloudflare Access JWT verification (cryptographic)
    cf_jwt = request.headers.get("Cf-Access-Jwt-Assertion", "")
    if cf_jwt and config.cf_access_team_domain and config.cf_access_aud:
        actor = _verify_cf_jwt(cf_jwt, config.cf_access_team_domain, config.cf_access_aud)
        if actor:
            return actor

    # 3. Trusted CF Access header fallback (only when explicitly enabled)
    if cf_jwt and config.trust_cf_access_header:
        return request.headers.get("Cf-Access-Authenticated-User-Email") or "cf-access"

    # 4. Optional read-only LAN access (never permits writes without auth)
    if config.allow_unauthenticated_lan and not is_write:
        return "lan-ro"

    raise HTTPException(status_code=401, detail="Authentication required")
