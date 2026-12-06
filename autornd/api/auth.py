"""Authentication middleware — JWT tokens + API key fallback."""

from __future__ import annotations

import hashlib
import ipaddress
import os
import secrets
from datetime import datetime, timedelta, timezone

import jwt
from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from autornd.config import settings

_PUBLIC_PATHS = {"/", "/api/health", "/api/auth/register", "/api/auth/login"}

# Ruling D45 (1): unauthenticated serving is loopback-only. These are the
# addresses of callers physically on this machine — the loopback interface.
# The host comes from the socket peer, not from anything a request can carry,
# so it cannot be spoofed remotely. Starlette's in-process test client reports
# 'testclient' as its host; it is deliberately NOT accepted here: a test that
# wants remote-caller behaviour passes a client host, and the rule is never
# widened to make a test pass.

def _loopback_name(host: str) -> bool:
    """Is `host` a name for this machine: `localhost`, or a loopback IP literal?

    Audit of 2026-12-06 (F1): the test was `host.startswith("127.")`, a string
    prefix, so `127.attacker.example` passed as local and the rebinding fix of
    2026-12-02 (S6-1) could be walked around by any name that began 127. An
    address is decided by parsing it, never by how its text begins."""
    host = host.strip().lower().rstrip(".")
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def _is_loopback(request: Request) -> bool:
    host = (request.client.host if request.client else "") or ""
    return _loopback_name(host)


def _named_locally(request: Request) -> bool:
    """Does the request name this machine in its Host header?

    Owner's ruling, 2026-12-02 (final audit S6-1): the loopback rule read only
    the socket peer, so a hostile web page could rebind its own name to
    127.0.0.1 and have the visitor's browser start runs and change settings on
    a server with no key. The browser still sends the page's own name as Host,
    so a loopback caller is trusted only when Host is a name for this machine.
    """
    host = request.headers.get("host", "").strip().lower()
    if host.startswith("["):
        host = host[1:].split("]", 1)[0]
    elif host.count(":") == 1:
        host = host.split(":", 1)[0]
    return _loopback_name(host)


def _is_local_caller(request: Request) -> bool:
    """A loopback peer that names this machine: the caller the rule trusts."""
    return _is_loopback(request) and _named_locally(request)


_UNAUTHENTICATED_REMOTE_FIX = (
    "This server has no authentication configured and serves loopback callers "
    "only. Set API_KEY or JWT_SECRET in .env to serve remote callers — accounts "
    "are created from this machine, never remotely — or set "
    "ALLOW_UNAUTHENTICATED_REMOTE=1 to serve everyone without authentication "
    "(anyone who can reach this port can then spend the owner's credits)."
)

# Ruling D47 (1): a credential is the owner's to issue. An account is created
# only from this machine, under every authentication setting — the exhibit was
# a remote stranger registering (201) and being served (200) the moment
# JWT_SECRET was configured. The refusal names how an account comes to exist.
_REGISTRATION_FIX = (
    "Accounts are created from this machine only: ask the owner "
    "to run the registration on the server itself. A remote caller is served "
    "with a credential the owner issued — the API_KEY, or a token for an "
    "account created from this machine — or under ALLOW_UNAUTHENTICATED_REMOTE=1."
)

_jwt_secret: str = ""


def _get_jwt_secret() -> str:
    global _jwt_secret
    if not _jwt_secret:
        _jwt_secret = settings.jwt_secret or secrets.token_hex(32)
    return _jwt_secret


# PBKDF2-SHA256 work factor. Audit of 2026-12-06 (F9): 260,000 was below the
# 600,000 OWASP's password storage guidance gives for PBKDF2-HMAC-SHA256; 600,000
# took about 75 ms on the audit machine, run off the event loop. The count is
# stored in the hash, so it can be raised again without stranding an account.
PBKDF2_ITERATIONS = 600_000
# Hashes written before the count was stored are "salt:dk" at this count; they
# still verify, and are rewritten at the current count on the next good login.
_LEGACY_ITERATIONS = 260_000
_SCHEME = "pbkdf2_sha256"


def hash_password(password: str, iterations: int = PBKDF2_ITERATIONS) -> str:
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"{_SCHEME}${iterations}${salt.hex()}${dk.hex()}"


def _parts(hashed: str) -> tuple[int, bytes, str]:
    if hashed.startswith(_SCHEME + "$"):
        _, iterations, salt_hex, dk_hex = hashed.split("$", 3)
        return int(iterations), bytes.fromhex(salt_hex), dk_hex
    salt_hex, dk_hex = hashed.split(":", 1)
    return _LEGACY_ITERATIONS, bytes.fromhex(salt_hex), dk_hex


def verify_password(password: str, hashed: str) -> bool:
    try:
        iterations, salt, dk_hex = _parts(hashed)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
        return secrets.compare_digest(dk.hex(), dk_hex)
    except (ValueError, TypeError):
        return False


def needs_rehash(hashed: str) -> bool:
    """Was this hash written at a lower work factor than the current one?"""
    try:
        return _parts(hashed)[0] < PBKDF2_ITERATIONS
    except (ValueError, TypeError):
        return False


# A hash no password matches, checked when the username is unknown so that a
# login for a missing account takes as long as one for a real account. Before
# this, an unknown name skipped the hash and answered measurably sooner, which
# told a caller which accounts exist (audit of 2026-12-06, F9).
_NO_ACCOUNT_HASH = hash_password(secrets.token_hex(16))


class LoginThrottle:
    """Refuse a login after repeated failures for one name from one address.

    Audit of 2026-12-06 (F9): login was public and unthrottled, so a password
    could be guessed at the rate the server answers. Chosen, not measured: five
    failures in fifteen minutes lock that name from that address until the
    window has passed; a good login clears the count. In memory, like the run
    gate: one server process (main.py, end_stranded_runs)."""

    FAILURES = 5
    WINDOW_SECONDS = 15 * 60
    # The most name-and-address pairs kept at once. Login is public, so a caller
    # sending a new name with every request would otherwise grow the table
    # without end. Past this, pairs whose last failure has left the window are
    # dropped, then the longest quiet. Chosen, not measured: at about 75 ms of
    # hashing a failure, filling it takes a caller some 12 minutes of one core.
    MAX_KEYS = 10_000

    def __init__(self) -> None:
        self._failures: dict[tuple[str, str], list[float]] = {}

    def _recent(self, key: tuple[str, str], now: float) -> list[float]:
        kept = [t for t in self._failures.get(key, []) if now - t < self.WINDOW_SECONDS]
        if kept:
            self._failures[key] = kept
        else:
            self._failures.pop(key, None)
        return kept

    def retry_after(self, key: tuple[str, str], now: float) -> int | None:
        """Seconds until this key may try again, or None when it may now."""
        recent = self._recent(key, now)
        if len(recent) < self.FAILURES:
            return None
        return max(1, int(self.WINDOW_SECONDS - (now - recent[0])) + 1)

    def failed(self, key: tuple[str, str], now: float) -> None:
        self._failures.setdefault(key, []).append(now)
        if len(self._failures) > self.MAX_KEYS:
            self._sweep(now)

    def _sweep(self, now: float) -> None:
        for stale in [k for k, times in self._failures.items()
                      if now - times[-1] >= self.WINDOW_SECONDS]:
            del self._failures[stale]
        excess = len(self._failures) - self.MAX_KEYS
        if excess > 0:
            quietest = sorted(self._failures, key=lambda k: self._failures[k][-1])
            for k in quietest[:excess]:
                del self._failures[k]

    def succeeded(self, key: tuple[str, str]) -> None:
        self._failures.pop(key, None)


def create_token(user_id: int, username: str) -> str:
    payload = {
        "sub": str(user_id),
        "username": username,
        "exp": datetime.now(timezone.utc) + timedelta(hours=72),
        "iat": datetime.now(timezone.utc),
    }
    return jwt.encode(payload, _get_jwt_secret(), algorithm="HS256")


def decode_token(token: str) -> dict | None:
    try:
        data = jwt.decode(token, _get_jwt_secret(), algorithms=["HS256"])
        data["sub"] = int(data["sub"])
        return data
    except (jwt.ExpiredSignatureError, jwt.InvalidTokenError, ValueError, KeyError):
        return None


class APIKeyMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> Response:
        # Ruling D45 (1): /api/health stays open to everyone — CI's docker
        # job reads it from outside the container and must stay green.
        if request.url.path == "/api/health":
            return await call_next(request)

        # Ruling D47 (1): accounts are created from this machine, under every
        # authentication setting. Login stays public — it needs the password of
        # an account that already exists, which only the owner could have
        # created.
        if request.url.path == "/api/auth/register" and not _is_local_caller(request):
            return JSONResponse(status_code=403,
                                content={"detail": _REGISTRATION_FIX})

        # No authentication configured: loopback only, unless the operator
        # deliberately opened it (logged at startup, reported by /api/health).
        if (not settings.api_key and not settings.jwt_secret
                and not settings.allow_unauthenticated_remote
                and not _is_local_caller(request)):
            return JSONResponse(status_code=403,
                                content={"detail": _UNAUTHENTICATED_REMOTE_FIX})

        if request.url.path in _PUBLIC_PATHS or request.url.path.startswith("/static"):
            return await call_next(request)

        auth_header = request.headers.get("Authorization", "")
        token = auth_header[7:] if auth_header.startswith("Bearer ") else ""

        # Try JWT first
        if token:
            payload = decode_token(token)
            if payload:
                request.state.user_id = payload.get("sub")
                request.state.username = payload.get("username")
                return await call_next(request)

        # Fall back to API key
        # Bytes, not str: compare_digest refuses a str that is not ASCII, and a
        # token of "café" answered 500 (final audit, 2026-12-02).
        if settings.api_key and token and secrets.compare_digest(
                token.encode("utf-8"), settings.api_key.encode("utf-8")):
            request.state.user_id = None
            request.state.username = None
            return await call_next(request)

        # No auth required if neither api_key nor jwt_secret is configured
        if not settings.api_key and not settings.jwt_secret:
            request.state.user_id = None
            request.state.username = None
            return await call_next(request)

        return JSONResponse(
            status_code=401,
            content={"detail": "Invalid or missing credentials"},
        )
