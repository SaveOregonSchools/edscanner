# Adapted from SaveOregonSchools/CFOR 80daf58 (AGPLv3).
"""Read-only eligibility checks and the private first-login socket client."""
import json
import os
import socket
import sqlite3
import stat
from pathlib import Path
from time import monotonic

from . import workspaces
from ed_auth import ConfigurationError


def configured_socket() -> str | None:
    value = os.getenv("EDSCANNER_PROVISION_SOCKET")
    if value is None:
        return None
    path = Path(value)
    if (not path.is_absolute() or not path.name or ".." in path.parts
            or value != str(path) or not value.isprintable() or value != value.strip()
            or len(os.fsencode(value)) > 107):
        raise ConfigurationError("Set EDSCANNER_PROVISION_SOCKET to an absolute Unix socket path.")
    return value


def missing_binding(base: Path, user_id: str) -> bool:
    """Only a confirmed absent row is eligible. Even sealed rows count as present."""
    workspaces.check_uuid(user_id)
    workspaces.check_path(base.parent, directory=True)
    workspaces.check_path(workspaces.users_dir(base), directory=True)
    try:
        with workspaces.readonly(workspaces.map_path(base), private=True) as db:
            db.execute("BEGIN")
            if db.execute("PRAGMA user_version").fetchone() != (1,):
                raise workspaces.WorkspaceError("Unsupported workspace map.")
            row = db.execute(
                "SELECT workspace, legacy_id, sealed FROM bindings WHERE uuid=?", (user_id,)
            ).fetchone()
            if row is not None:
                return False
            objects = db.execute("SELECT type, name FROM sqlite_master WHERE sql IS NOT NULL").fetchall()
            if (objects != [("table", "bindings")]
                    or db.execute("PRAGMA journal_mode").fetchone() != ("delete",)
                    or db.execute("PRAGMA integrity_check(1)").fetchone() != ("ok",)):
                raise workspaces.WorkspaceError("Invalid workspace map.")
            return True
    except sqlite3.Error:
        raise workspaces.WorkspaceError("Workspace map unavailable.") from None


def _private_socket(path):
    info = Path(path).lstat()
    if (not stat.S_ISSOCK(info.st_mode) or not hasattr(os, "geteuid")
            or info.st_uid != os.geteuid() or info.st_mode & 0o077):
        raise PermissionError


def request_workspace(socket_path: str, identity) -> None:
    """Send one verified session to the helper. Never relay a reply or a credential."""
    fields = {name: getattr(identity, name) for name in ("user_id", "session_id", "role", "app_id")}
    payload = json.dumps(fields, separators=(",", ":")).encode("ascii") + b"\n"
    if not hasattr(socket, "AF_UNIX") or len(payload) > 512:
        raise workspaces.WorkspaceError("Workspace provisioning unavailable.")
    deadline = monotonic() + 10

    def remaining():
        seconds = deadline - monotonic()
        if seconds <= 0:
            raise TimeoutError
        return seconds

    try:
        _private_socket(socket_path)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
            stream.settimeout(remaining())
            stream.connect(socket_path)
            stream.settimeout(remaining())
            stream.sendall(payload)
            stream.shutdown(socket.SHUT_WR)
            reply = b""
            while len(reply) < 4:
                stream.settimeout(remaining())
                chunk = stream.recv(4 - len(reply))
                if not chunk:
                    if reply == b"OK\n":
                        return
                    break
                reply += chunk
    except OSError:
        pass
    raise workspaces.WorkspaceError("Workspace provisioning unavailable.")
