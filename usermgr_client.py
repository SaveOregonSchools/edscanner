"""UserMgr app integration. Requires only Python 3.10+ and its standard library.

Run registration from a trusted setup process. The one-time token is never
needed by the running app. See trusted_identity() for proxy requirements,
trusted_session() for per-login state and Revalidator for long-running work.
"""

import argparse
import getpass
import json
import re
import ssl
import sys
import warnings
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlsplit
from uuid import UUID

_APP_ID = re.compile(r"[a-z][a-z0-9-]{1,47}")
_OPAQUE = re.compile(r"[A-Za-z0-9_-]{43}")


class RegistrationError(Exception):
    """Registration failed or could not be confirmed. Safe to show operators."""


def _destination(origin: str) -> tuple[str, int]:
    if re.fullmatch(r"https://(?:[a-zA-Z0-9.-]+|\[[0-9a-fA-F:.]+\])(?::[0-9]{1,5})?/?", origin):
        try:
            url = urlsplit(origin)
            if url.hostname and url.port != 0:
                return url.hostname, url.port or 443
        except ValueError:
            pass
    raise RegistrationError("Supply a trusted HTTPS origin such as https://host.example.")


def register_app(origin: str, app_id: str, name: str, path: str, token: str) -> dict:
    """Submit one registration for approval at a preconfigured UserMgr origin.

    Keep the origin under operator control. Never accept it from a browser.
    If the response is lost, check the registry before issuing another token.
    """
    host, port = _destination(origin)
    if not _APP_ID.fullmatch(app_id) or not re.fullmatch(r"/[a-z0-9][a-z0-9_-]{0,63}/", path):
        raise RegistrationError("Check the app ID and top-level path against the invitation.")
    name = name.strip()
    if not 1 <= len(name) <= 80 or not name.isprintable():
        raise RegistrationError("The name must contain 1 to 80 printable characters.")
    if not _OPAQUE.fullmatch(token):
        raise RegistrationError("Check the one-time registration token.")

    payload = {"app_id": app_id, "name": name, "path": path}
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
    try:
        # A single direct request. Never forward the token on a redirect.
        conn = HTTPSConnection(host, port, timeout=10, context=ssl.create_default_context())
        try:
            conn.request("POST", "/usermgr/api/register", json.dumps(payload).encode(), headers)
            response = conn.getresponse()
            if response.status != 201:
                raise RegistrationError(f"UserMgr rejected registration (HTTP {response.status}).")
            data = response.read(16385)
        finally:
            conn.close()
    except ssl.SSLError:
        raise RegistrationError("TLS failed. Check the UserMgr hostname and certificate.") from None
    except (OSError, HTTPException, ValueError):
        raise RegistrationError(
            "Connection failed. Check the UserMgr registry before retrying."
        ) from None

    try:
        if len(data) <= 16384:
            result = json.loads(data)
            if result == {**payload, "status": "pending"}:
                return result
    except (ValueError, RecursionError):
        pass
    raise RegistrationError("Unexpected response. Check the UserMgr registry before retrying.")


@dataclass(frozen=True)
class Identity:
    user_id: str
    role: str
    app_id: str


@dataclass(frozen=True)
class SessionIdentity(Identity):
    """The session ID distinguishes logins within one app. It cannot sign anyone in."""

    session_id: str


def _valid_user_id(value: str) -> bool:
    if not isinstance(value, str):
        return False
    try:
        uid = UUID(value)
    except ValueError:
        return False
    return bool(uid.int) and str(uid) == value


def trusted_identity(headers: Mapping[str, str], app_id: str) -> Identity | None:
    """Read a request authenticated by the trusted UserMgr reverse proxy.

    Header values alone cannot establish authenticity. The backend must only
    accept connections from the proxy, which must overwrite all three headers
    after successful authorization. Pass a fixed expected app ID from config.
    Deny the request if this returns None. Check each request independently.
    """
    fields = {}
    for key, value in headers.items():
        key = key.lower()
        if key in ("x-usermgr-id", "x-usermgr-app", "x-usermgr-role"):
            if key in fields or not isinstance(value, str):
                return None
            fields[key] = value
    if not _APP_ID.fullmatch(app_id) or fields.get("x-usermgr-app") != app_id:
        return None
    role = fields.get("x-usermgr-role")
    if role not in ("User", "Admin"):
        return None
    user_id = fields.get("x-usermgr-id", "")
    if not _valid_user_id(user_id):
        return None
    return Identity(user_id, role, app_id)


def trusted_session(headers: Mapping[str, str], app_id: str) -> SessionIdentity | None:
    """Require four verified proxy headers, including X-UserMgr-Session.

    Apply the same proxy restrictions as trusted_identity(). The proxy must
    also discard and replace the session header. Reject missing session
    information, even when the three legacy identity fields are present.
    """
    identity = trusted_identity(headers, app_id)
    if identity is None:
        return None
    sessions = [v for k, v in headers.items() if k.lower() == "x-usermgr-session"]
    if len(sessions) != 1 or not isinstance(sessions[0], str) or not _OPAQUE.fullmatch(sessions[0]):
        return None
    return SessionIdentity(identity.user_id, identity.role, app_id, sessions[0])


class Revalidator:
    """Check continued access for work started by a trusted proxy request.

    Use operator-controlled settings and a dedicated per-app check key.
    Keep the key server-side. Only pass identities from trusted_session().
    A positive check cannot authenticate a new request.
    """

    __slots__ = ("_app_id", "_context", "_host", "_key", "_port")

    def __init__(self, origin: str, app_id: str, key: str):
        try:
            self._host, self._port = _destination(origin)
        except (RegistrationError, TypeError):
            raise ValueError("Supply a trusted UserMgr HTTPS origin.") from None
        if not isinstance(app_id, str) or not _APP_ID.fullmatch(app_id):
            raise ValueError("Supply the expected UserMgr application ID.")
        if not isinstance(key, str) or not _OPAQUE.fullmatch(key):
            raise ValueError("Check the application's revalidation key.")
        self._app_id = app_id
        self._key = key
        self._context = ssl.create_default_context()

    def is_active(self, identity: SessionIdentity) -> bool:
        """Return False on denial or failure. Stop the operation immediately."""
        if (
            not isinstance(identity, SessionIdentity)
            or identity.app_id != self._app_id
            or identity.role not in ("User", "Admin")
            or not _valid_user_id(identity.user_id)
            or not isinstance(identity.session_id, str)
            or not _OPAQUE.fullmatch(identity.session_id)
        ):
            return False
        payload = {
            "app_id": self._app_id,
            "user_id": identity.user_id,
            "role": identity.role,
            "session_id": identity.session_id,
        }
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self._key}"}
        try:
            conn = HTTPSConnection(self._host, self._port, timeout=3, context=self._context)
            with closing(conn):
                conn.request(
                    "POST", "/usermgr/api/revalidate", json.dumps(payload).encode(), headers
                )
                response = conn.getresponse()
                # HTTPResponse.getheader combines duplicate values, which also fail this check.
                return response.status == 204 and response.getheader("X-UserMgr-Result") == "active"
        except (OSError, HTTPException, ValueError):
            return False


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Register an application with UserMgr for approval."
    )
    parser.add_argument("--origin", required=True, help="UserMgr HTTPS origin, without a path")
    parser.add_argument("--app-id", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--path", required=True, help="Top-level application path, e.g. /reports/")
    args = parser.parse_args()
    try:
        if sys.stdin.isatty():
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                token = getpass.getpass("One-time UserMgr registration token: ")
        else:
            token = sys.stdin.readline(256).rstrip("\r\n")
        register_app(args.origin, args.app_id, args.name, args.path, token)
    except RegistrationError as exc:
        parser.error(str(exc))
    except (getpass.GetPassWarning, EOFError, OSError):
        parser.error("Cannot read the token privately. Use a terminal or pipe it through stdin.")
    print("Registration submitted. A UserMgr administrator must approve the application.")


if __name__ == "__main__":
    main()
