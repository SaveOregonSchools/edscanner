# Adapted from SaveOregonSchools/CFOR 80daf58 (AGPLv3).
"""Opt-in Linux socket service for first visits to a protected EdScanner installation."""

import argparse
import json
import os
import socket
import sqlite3
import stat
import struct
import sys
from pathlib import Path
from time import monotonic

from . import provision_store
from ed_auth import APP_ID, build_checker
from .workspaces import WorkspaceError


def _identity(conn):
    """Read one bounded request from the local EdScanner process, never a browser."""
    from usermgr_client import trusted_session

    credentials = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    if struct.unpack("3i", credentials)[1] != os.geteuid():
        raise PermissionError
    deadline = monotonic() + 2
    data = bytearray()
    while len(data) <= 512:
        conn.settimeout(max(0, deadline - monotonic()))
        part = conn.recv(513 - len(data))
        if not part:
            break
        data.extend(part)
    if len(data) > 512 or not data.endswith(b"\n") or data.count(b"\n") != 1:
        raise ValueError

    def unique(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError
        return fields

    msg = json.loads(data.decode("ascii"), object_pairs_hook=unique)
    if (not isinstance(msg, dict) or set(msg) != {"user_id", "session_id", "app_id", "role"}
            or any(type(v) is not str or not v.isascii() for v in msg.values())):
        raise ValueError
    # Use the same validation as the web process. The manager must independently
    # confirm the entire session and grant before this can create any data.
    identity = trusted_session({
        "X-UserMgr-Id": msg["user_id"], "X-UserMgr-Session": msg["session_id"],
        "X-UserMgr-Role": msg["role"], "X-UserMgr-App": msg["app_id"],
    }, APP_ID)
    if identity is None:
        raise ValueError
    return identity


def handle(conn, base, history, checker):
    with conn:
        try:
            identity = _identity(conn)
            provision_store.provision_once(
                base, history, identity.user_id, lambda: checker.is_active(identity) is True,
            )
        except Exception as error:
            # Never log the request, a private path, or exception text containing it.
            print(f"Workspace request declined ({type(error).__name__}).", file=sys.stderr)
            return
        try:
            conn.settimeout(1)
            conn.sendall(b"OK\n")
        except OSError:
            pass  # A retry resolves the committed binding.


def serve(history):
    env = os.environ
    base = Path(env["EDSCANNER_DB_PATH"])
    path = Path(env["EDSCANNER_PROVISION_SOCKET"])
    info = path.lstat()
    if (env.get("EDSCANNER_ACCESS_MODE") != "usermgr" or not base.is_absolute()
            or not path.is_absolute() or not stat.S_ISSOCK(info.st_mode)
            or info.st_uid != os.geteuid() or info.st_mode & 0o077
            or env.get("LISTEN_PID") != str(os.getpid()) or env.get("LISTEN_FDS") != "1"):
        raise ValueError
    checker = build_checker()
    with socket.socket(fileno=3) as listener:
        if (listener.family != socket.AF_UNIX or listener.type != socket.SOCK_STREAM
                or listener.getsockname() != str(path)
                or not listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)):
            raise ValueError
        # systemd keeps the listening socket open and starts us again on demand.
        listener.settimeout(60)
        while True:
            try:
                conn, _ = listener.accept()
            except TimeoutError:
                return
            handle(conn, base, history, checker)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("verify", "serve"):
        command = commands.add_parser(name)
        command.add_argument("--history", type=Path, required=True)
        if name != "serve":
            command.add_argument("--database", type=Path, required=True)
    args = parser.parse_args(argv)
    if not args.history.is_absolute() or (args.command != "serve" and not args.database.is_absolute()):
        parser.error("Use absolute paths for the protected research and ownership files.")
    try:
        if args.command == "serve":
            serve(args.history)
        else:
            provision_store.verify(args.database, args.history)
            print("Workspace ownership history verified.")
    except (ImportError, KeyError, OSError, ValueError, sqlite3.Error, WorkspaceError):
        parser.error("Check the protected configuration, private files and ownership history.")


if __name__ == "__main__":
    main()
