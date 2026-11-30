"""Authentication, rate limiting and startup configuration checks."""
import hmac
import math
import time
from collections import deque
from urllib.parse import parse_qs, urlsplit

from fastapi import Depends, HTTPException, Request

from app.config import Settings, settings

MIN_TOKEN_LENGTH = 32


class RateLimiter:
    """Sliding-window counter per key, in process memory (one API worker)."""

    def __init__(self, limit: int, window_s: float, clock=time.monotonic, max_keys: int = 10_000):
        self.limit, self.window_s, self.clock, self.max_keys = limit, window_s, clock, max_keys
        self._hits: dict[str, deque[float]] = {}

    def _live(self, key: str) -> deque[float]:
        hits = self._hits.setdefault(key, deque())
        cutoff = self.clock() - self.window_s
        while hits and hits[0] <= cutoff:
            hits.popleft()
        return hits

    def retry_after(self, key: str) -> float | None:
        """Seconds until the key may try again, or None if it is under the limit."""
        hits = self._live(key)
        return hits[0] + self.window_s - self.clock() if len(hits) >= self.limit else None

    def record(self, key: str) -> None:
        self._live(key).append(self.clock())
        if len(self._hits) > self.max_keys:
            for k in [k for k in self._hits if not self._live(k)]:
                del self._hits[k]


auth_failures = RateLimiter(limit=10, window_s=60)
requests = RateLimiter(limit=300, window_s=60)


def client_ip(request: Request) -> str:
    """The caller's address, for rate limiting.

    X-Forwarded-For is only believed for the `proxy_hops` entries our own proxies appended (counted from the right);
    anything further left was written by the client and could be forged to dodge the limits.
    """
    peer = request.client.host if request.client else "unknown"
    hops = settings.proxy_hops
    if hops <= 0:
        return peer
    entries = [e.strip() for e in request.headers.get("x-forwarded-for", "").split(",") if e.strip()]
    return entries[-hops] if len(entries) >= hops else peer


def _too_many(wait: float) -> HTTPException:
    return HTTPException(429, "too many requests", headers={"Retry-After": str(math.ceil(wait))})


def limit_requests(request: Request) -> None:
    ip = client_ip(request)
    if (wait := requests.retry_after(ip)) is not None:
        raise _too_many(wait)
    requests.record(ip)


def _require_bearer(request: Request, expected: str) -> None:
    """Bearer token, compared in constant time. Repeated failures lock the client out for a minute."""
    ip = client_ip(request)
    if (wait := auth_failures.retry_after(ip)) is not None:
        raise _too_many(wait)
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    token = token.strip()
    if not (scheme.lower() == "bearer" and token and hmac.compare_digest(token.encode(), expected.encode())):
        auth_failures.record(ip)
        raise HTTPException(401, "invalid or missing token", headers={"WWW-Authenticate": "Bearer"})


def require_auth(request: Request) -> None:
    if not settings.api_token:  # only reachable in development; validate_settings forbids this elsewhere
        return
    _require_bearer(request, settings.api_token)


def require_cycle_token(request: Request) -> None:
    """The scheduler's token. It can start a cycle and nothing else; without one configured the endpoint does not exist."""
    if not settings.cycle_token:
        raise HTTPException(404, "not found")
    _require_bearer(request, settings.cycle_token)


PROTECTED = [Depends(limit_requests), Depends(require_auth)]


def validate_database(s: Settings) -> None:
    """Outside development a local SQLite file is refused (hosts wipe it on restart, silently losing the ledger), and so is a
    remote database without TLS: the hosted database is reached over the internet."""
    if s.app_env == "development":
        return
    if s.database_url.startswith("sqlite"):
        raise RuntimeError("DATABASE_URL must point at a persistent database (for example Postgres) when APP_ENV is not 'development'")
    url = urlsplit(s.database_url)
    sslmode = parse_qs(url.query).get("sslmode", [""])[0]
    if url.hostname not in ("localhost", "127.0.0.1", "::1") and sslmode not in ("require", "verify-ca", "verify-full"):
        raise RuntimeError("DATABASE_URL must use TLS: add sslmode=require (Neon's connection strings already include it)")


def validate_settings(s: Settings) -> None:
    """Refuses to start outside development with a missing or weak token, a wildcard CORS policy or a throwaway database."""
    if s.app_env == "development":
        return
    validate_database(s)
    if len(s.api_token) < MIN_TOKEN_LENGTH:
        raise RuntimeError(f"API_TOKEN must be at least {MIN_TOKEN_LENGTH} characters when APP_ENV is not 'development'")
    if s.cycle_token and len(s.cycle_token) < MIN_TOKEN_LENGTH:
        raise RuntimeError(f"CYCLE_TOKEN must be at least {MIN_TOKEN_LENGTH} characters when it is set")
    if s.cycle_token and hmac.compare_digest(s.cycle_token.encode(), s.api_token.encode()):
        raise RuntimeError("CYCLE_TOKEN must differ from API_TOKEN, or the scheduler could use the whole API")
    origins = [o.strip() for o in s.cors_origins.split(",") if o.strip()]
    if not origins or "*" in origins:
        raise RuntimeError("CORS_ORIGINS must list explicit origins when APP_ENV is not 'development'")
