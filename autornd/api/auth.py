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


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 260_000)
    return salt.hex() + ":" + dk.hex()


def verify_password(password: str, hashed: str) -> bool:
    try:
        salt_hex, dk_hex = hashed.split(":", 1)
        salt = bytes.fromhex(salt_hex)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 260_000)
        return secrets.compare_digest(dk.hex(), dk_hex)
    except (ValueError, TypeError):
        return False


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
