"""Ingress, login-bound browser state and UserMgr checks for EdScanner.

usermgr_client.py is vendored unmodified from SaveOregonSchools/UserMgr
cbc8611bf9e0911981c79c6ad03a67b6a79b6af2 (AGPL-3.0-only). Standalone
installations need neither the module nor a running identity service.
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import socket
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

from flask import abort, current_app, g, has_app_context, request, session
from werkzeug.middleware.proxy_fix import ProxyFix

APP_ID = "edscanner"
APP_PATH = "/edscanner/"
COOKIE = "edscanner_session"
_gateway = None  # Single app process. Worker threads run outside Flask contexts.


class ConfigurationError(RuntimeError):
    pass


def _secret(name):
    path = Path(os.environ[name])
    if (not path.is_absolute() or not path.is_file()
            or os.name == "posix" and path.stat().st_mode & 0o077):
        raise ValueError
    token = path.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[a-zA-Z0-9_-]{43}", token):
        raise ValueError
    return token


def _origin(name):
    value = os.environ[name]
    if (not re.fullmatch(r"https://[a-z0-9][a-z0-9.-]*(?::[1-9][0-9]{0,4})?", value)
            or urlsplit(value).port == 443):
        raise ValueError
    return value


def build_checker():
    """A provisioner can check the original binding without the ingress key."""
    from usermgr_client import Revalidator

    return Revalidator(_origin("USERMGR_ORIGIN"), APP_ID, _secret("EDSCANNER_RECHECK_KEY_FILE"))


def identity_from_job(user_id, role, session_id):
    """Parse a persisted binding for *revalidation only*, never for sign-in."""
    from usermgr_client import trusted_session

    return trusted_session({
        "X-UserMgr-Id": user_id, "X-UserMgr-App": APP_ID,
        "X-UserMgr-Role": role, "X-UserMgr-Session": session_id,
    }, APP_ID)


class _Gateway:
    def __init__(self):
        try:
            from usermgr_client import trusted_session

            self.manager = _origin("USERMGR_ORIGIN")
            self.origin = _origin("EDSCANNER_ORIGIN")
            if urlsplit(self.origin).hostname != urlsplit(self.manager).hostname:
                raise ValueError
            self._proxy_key = _secret("EDSCANNER_PROXY_KEY_FILE")
            if self._proxy_key == _secret("EDSCANNER_RECHECK_KEY_FILE"):
                raise ValueError
            self.checker = build_checker()
            self._parse = trusted_session
        except (ImportError, SyntaxError, KeyError, OSError, ValueError):
            raise ConfigurationError(
                "Check the UserMgr client, HTTPS origins and private EdScanner key files."
            ) from None

    def identify(self):
        # The WSGI socket is set by Gunicorn, outside the HTTP header namespace.
        # Restrict its filesystem permissions to the service and trusted proxy.
        peer = request.environ.get("gunicorn.socket")
        headers = request.headers
        if (not hasattr(socket, "AF_UNIX") or getattr(peer, "family", None) != socket.AF_UNIX
                or not secrets.compare_digest(
                    headers.get("X-EdScanner-Proxy", "").encode(), self._proxy_key.encode())
                or headers.get("Host") != self.origin.removeprefix("https://")
                or headers.get("X-Forwarded-Proto") != "https" or not request.is_secure
                or headers.get("X-Forwarded-Prefix") != APP_PATH[:-1]
                or request.script_root != APP_PATH[:-1] or "Authorization" in headers
                or "Forwarded" in headers or "X-Forwarded-Host" in headers
                or set(request.cookies) - {COOKIE} or len(request.cookies.getlist(COOKIE)) > 1):
            abort(403)
        actor = self._parse(headers, APP_ID)
        if not self.active(actor):
            abort(403)
        return actor

    def active(self, identity):
        try:
            return identity is not None and self.checker.is_active(identity) is True
        except Exception:
            return False


def _current_gateway():
    if has_app_context():
        return current_app.extensions.get("ed_auth")
    return _gateway


def protected_mode() -> bool:
    # A worker imported separately from app.py must not mistake a missing
    # checker for permission to run a protected installation as standalone.
    return _current_gateway() is not None or os.getenv("EDSCANNER_ACCESS_MODE") == "usermgr"


def is_active(identity) -> bool:
    """Recheck the exact original UUID, role, app and login. Never cache grants."""
    gateway = _current_gateway()
    return gateway.active(identity) if gateway else identity is None and not protected_mode()


def _local_only():
    if (request.remote_addr not in {"127.0.0.1", "::1"}
            or not re.fullmatch(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]+)?", request.host)
            or any(k.lower().startswith(("x-usermgr-", "x-forwarded-", "forwarded", "x-edscanner-"))
                   for k in request.headers.keys())):
        abort(403)


def _bind(identity):
    # Do not expose the UserMgr UUID or login handle in a readable signed cookie.
    binding = ("|".join((APP_ID, identity.user_id, identity.role, identity.session_id))
               if identity else "standalone")
    owner = hashlib.sha256(binding.encode()).hexdigest()
    if session.get("owner") != owner:
        session.clear()
        if request.method == "POST":
            abort(403, "Form expired. Reload the page and try again.")
        session.update(owner=owner, csrf=secrets.token_urlsafe(32))


def _validate_post(gateway):
    origin = request.headers.get("Origin")
    expected = gateway.origin if gateway else request.host_url.rstrip("/")
    if (gateway or origin is not None) and origin != expected:
        abort(403)
    if request.mimetype not in ("application/x-www-form-urlencoded", "multipart/form-data"):
        abort(415)
    if request.files:
        abort(400)
    values = request.form.getlist("csrf_token") + request.headers.getlist("X-CSRF-Token")
    token = session.get("csrf")
    if (not token or len(values) != 1
            or not secrets.compare_digest(values[0].encode(), token.encode())):
        abort(403, "Form expired. Reload the page and try again.")


def _guard_stream(chunks, gateway, identity):
    """Stop a transfer on revocation. Raising prevents a successful partial CSV."""
    deadline = 0
    sent = 0
    try:
        for chunk in chunks:
            if sent >= 1024 * 1024 or monotonic() >= deadline:
                if not gateway.active(identity):
                    raise RuntimeError("Download interrupted. Sign in and retry.")
                deadline, sent = monotonic() + 1, 0
            sent += len(chunk)
            yield chunk
    finally:
        if hasattr(chunks, "close"):
            chunks.close()


def _headers(response):
    identity = g.get("identity")
    gateway = _current_gateway()
    if gateway and identity and response.status_code < 400:
        if not gateway.active(identity):
            response.close()
            response = current_app.response_class("Access could not be confirmed.", status=403)
            session.clear()
        elif response.is_streamed and request.endpoint != "static" and request.method != "HEAD":
            response.response = _guard_stream(response.response, gateway, identity)
    response.headers.update({
        "Cache-Control": "private, no-store",
        "Referrer-Policy": "same-origin",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Content-Security-Policy": "frame-ancestors 'none'; base-uri 'none'; form-action 'self'; "
                                   "object-src 'none'; connect-src 'self'; img-src 'self' data:; "
                                   "script-src 'self'",
    })
    return response


def install_auth(app, authorize, provision):
    """Call at startup, before any workers. Both callbacks receive None locally."""
    global _gateway
    mode = os.environ.get("EDSCANNER_ACCESS_MODE")
    if mode not in {"standalone", "usermgr"}:
        raise ConfigurationError("Set EDSCANNER_ACCESS_MODE explicitly to standalone or usermgr.")
    gateway = _Gateway() if mode == "usermgr" else None
    if gateway:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=0, x_proto=1, x_prefix=1)
    _gateway = app.extensions["ed_auth"] = gateway
    app.config.update(
        EDSCANNER_ACCESS_MODE=mode, SECRET_KEY=secrets.token_bytes(32),
        SESSION_COOKIE_NAME=COOKIE, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=bool(gateway), SESSION_COOKIE_PATH=APP_PATH if gateway else "/",
        PREFERRED_URL_SCHEME="https" if gateway else "http",
        PERMANENT_SESSION_LIFETIME=12 * 3600, MAX_CONTENT_LENGTH=4 * 1024 * 1024,
    )

    @app.before_request
    def authenticate():
        identity = gateway.identify() if gateway else _local_only()
        g.identity = identity
        if request.endpoint is None:
            return  # Normal 404 or 405, after checking access.
        if request.method not in {"GET", "HEAD", "POST"}:
            abort(403)
        if request.endpoint == "static":
            if request.method == "POST":
                abort(403)
            return
        if "csrf_token" in request.args:
            abort(400)
        authorize(identity)
        _bind(identity)
        if request.method == "POST":
            _validate_post(gateway)
        provision(identity)

    @app.context_processor
    def auth_ui():
        identity = g.get("identity")
        return {
            "protected_mode": bool(gateway),
            "is_admin": not gateway or bool(identity and identity.role == "Admin"),
            "current_user": {"username": "My account", "role": identity.role} if identity else None,
            "account_url": gateway.manager + "/usermgr/account" if gateway else None,
            "logout_url": gateway.manager + "/usermgr/signout" if gateway else None,
            "csrf_token": lambda: session["csrf"],
        }

    app.after_request(_headers)
