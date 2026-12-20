# Adapted from SaveOregonSchools/CFOR 80daf58 (AGPLv3).
"""Create a personal EdScanner workspace once, under a separate ownership ledger.

Only the offline operator may seed the ledger. The provisioning worker holds
both ownership databases under one SQLite write reservation. A personal file
left by an interrupted process is an orphan requiring operator reconciliation.
"""

from __future__ import annotations

import os
import secrets
import sqlite3
import stat
from collections.abc import Callable
from contextlib import closing, contextmanager
from pathlib import Path

from .workspaces import (
    WorkspaceError,
    check_closed,
    check_path,
    check_uuid,
    map_path,
    readonly,
    require_base,
    require_database,
    users_dir,
    workspace_file,
)

# Keep CFOR's sealed binding format and reject altered constraints or column order.
_BINDINGS = """
    CREATE TABLE bindings (
        uuid TEXT PRIMARY KEY NOT NULL,
        workspace TEXT UNIQUE NOT NULL,
        legacy_id INTEGER UNIQUE,
        sealed INTEGER NOT NULL CHECK (sealed IN (0, 1))
    )
"""
_INSTALLATION = "CREATE TABLE installation (database_path TEXT, ledger TEXT, owners INTEGER)"


@contextmanager
def _guard():
    try:
        yield
    except (OSError, sqlite3.Error, ValueError, OverflowError):
        raise WorkspaceError("Unable to verify the private provisioning store.") from None


def _paths(base: Path, history: Path, *, creating=False) -> None:
    if (not base.is_absolute() or not history.is_absolute()
            or base != base.resolve() or history != history.resolve()
            or base.parent in history.parents or history.parent in base.parents):
        raise WorkspaceError("Use separate absolute research and ownership directories without links.")
    check_path(base.parent, directory=True)
    check_path(users_dir(base), directory=True)
    check_path(map_path(base), private=True)
    check_path(history.parent, directory=True, private=True)
    if not creating:
        check_path(history, private=True)
    if os.name == "posix" and (
            stat.S_IMODE(history.parent.stat().st_mode) != 0o700
            or (not creating and stat.S_IMODE(history.stat().st_mode) != 0o600)):
        raise WorkspaceError("Use mode 0700 for the ledger directory and 0600 for its file.")


def exclusive(path):
    check_closed(path)
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)


def connect(path):
    return sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)


def seed(base: Path, history: Path) -> None:
    """Called exactly once by offline migration on a closed installation."""
    with _guard():
        require_base(base, offline=True)
        users_dir(base).mkdir(mode=0o700)
        os.close(exclusive(map_path(base)))
        _paths(base, history, creating=True)
        os.close(exclusive(history))
        for path in (map_path(base), history):
            with closing(connect(path)) as db, db:
                db.execute(_BINDINGS)
                if path == history:
                    db.execute(_INSTALLATION)
                    db.execute("INSERT INTO installation VALUES (?,?,0)", (str(base), str(history)))
                db.execute("PRAGMA user_version=1")
        verify(base, history)


def _files(base: Path, rows: list) -> None:
    """Use live schema checks, allowing active writers' SQLite sidecars."""
    require_base(base)
    expected = {}
    for uid, key, legacy, sealed in rows:
        check_uuid(uid)
        if (legacy is not None and type(legacy) is not int) or sealed not in (0, 1):
            raise WorkspaceError("Invalid historical binding.")
        path = workspace_file(base, key)
        expected[path.name] = path
    if len(expected) != len(rows):
        raise WorkspaceError("A personal file is assigned more than once.")
    for path in users_dir(base).iterdir():
        if path.name in expected:
            continue
        name, _, suffix = path.name.rpartition("-")
        if name not in expected or suffix not in ("journal", "wal", "shm"):
            raise WorkspaceError("Unexpected personal workspace file.")
        try:
            check_path(path)
        except WorkspaceError:
            # A writer may have closed and removed the sidecar during enumeration.
            if os.path.lexists(path):
                raise
    for uid, key, _, _ in rows:
        require_database(workspace_file(base, key), uid)


def _check(db: sqlite3.Connection, base: Path, history: Path) -> dict:
    for schema, expected in (("main", [_BINDINGS]), ("ledger", [_BINDINGS, _INSTALLATION])):
        objects = db.execute(
            f"SELECT sql FROM {schema}.sqlite_master WHERE sql IS NOT NULL ORDER BY name"
        )
        if ([sql.split() for sql, in objects] != [sql.split() for sql in expected]
                or db.execute(f"PRAGMA {schema}.user_version").fetchone() != (1,)
                or db.execute(f"PRAGMA {schema}.journal_mode").fetchone() != ("delete",)
                or db.execute(f"PRAGMA {schema}.quick_check").fetchall() != [("ok",)]):
            raise WorkspaceError("Invalid ownership database or unsupported journal mode.")
    rows = db.execute("SELECT * FROM main.bindings ORDER BY uuid").fetchall()
    recorded = db.execute("SELECT * FROM ledger.bindings ORDER BY uuid").fetchall()
    installation = db.execute("SELECT * FROM ledger.installation").fetchall()
    if (installation != [(str(base), str(history), len(rows))] or rows != recorded
            or len({row[0] for row in rows}) != len(rows)):
        raise WorkspaceError("Workspace map and ownership history disagree.")
    _files(base, rows)
    # Catch a map and history restored together from an older backup while
    # newer work still exists in the job ledger.
    bindings = {(uid, key) for uid, key, _, _ in rows}
    with readonly(base, private=True) as research:
        assignments = research.execute(
            "SELECT DISTINCT uuid, workspace FROM ed_job_owners WHERE uuid IS NOT NULL"
        )
        if any(tuple(pair) not in bindings for pair in assignments):
            raise WorkspaceError("Research ownership is missing from the workspace map.")
    return {uid: sealed for uid, _, _, sealed in rows}


@contextmanager
def _open(base: Path, history: Path, *, write=False):
    _paths(base, history)
    mode = "?mode=rw" if write else "?mode=ro"
    with closing(sqlite3.connect(map_path(base).as_uri() + mode, uri=True, timeout=10)) as db, db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("ATTACH DATABASE ? AS ledger", (history.as_uri() + mode,))
        if write:
            db.execute("PRAGMA main.synchronous=FULL")
            db.execute("PRAGMA ledger.synchronous=FULL")
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db, _check(db, base, history)


def verify(base: Path, history: Path) -> None:
    """Check a complete installation without creating or repairing any files."""
    with _guard(), _open(base, history):
        pass


def _authorize(active: Callable[[], bool]) -> None:
    try:
        if active() is True:
            return
    except Exception:
        pass
    raise WorkspaceError("No confirmed active EdScanner grant.")


def _unchanged(path: Path, created: os.stat_result) -> bool:
    check_closed(path)
    check_path(path, private=True)
    current = path.lstat()
    return (os.path.samestat(current, created) and current.st_size == created.st_size
            and current.st_mtime_ns == created.st_mtime_ns)


def _discard(path: Path, created: os.stat_result) -> None:
    """Only remove our own uncommitted file while still holding both locks."""
    try:
        if _unchanged(path, created):
            path.unlink()
    except (OSError, WorkspaceError):
        # Any uncertain residue will block further creation.
        pass


def provision_once(base: Path, history: Path, uid: str, active: Callable[[], bool]) -> None:
    """Provision a genuinely new owner, or accept a valid concurrent retry."""

    check_uuid(uid)
    with _guard(), _open(base, history, write=True) as (db, owners):
        if owners.get(uid):
            raise WorkspaceError("This historical association is sealed.")
        _authorize(active)
        if uid in owners:
            return

        key = secrets.token_hex(24)
        path = workspace_file(base, key)
        with os.fdopen(exclusive(path), "wb") as output:
            created = os.fstat(output.fileno())
        try:
            with closing(connect(path)) as personal:
                personal.execute("CREATE TABLE owner (uuid TEXT PRIMARY KEY, workspace TEXT UNIQUE)")
                personal.execute("INSERT INTO owner VALUES (?,?)", (uid, key))
                personal.execute("""CREATE TABLE preferences (
                    run_id INTEGER PRIMARY KEY, saved INTEGER NOT NULL DEFAULT 0,
                    archived INTEGER NOT NULL DEFAULT 0)""")
                personal.commit()
            initialized = path.lstat()
            if not os.path.samestat(initialized, created):
                raise WorkspaceError("The new personal file was replaced.")
            created = initialized
            require_database(path, uid, offline=True)
            for schema in ("main", "ledger"):
                db.execute(f"INSERT INTO {schema}.bindings VALUES (?,?,NULL,0)", (uid, key))
            db.execute("UPDATE ledger.installation SET owners=owners+1")
            _authorize(active)
            if not _unchanged(path, created):
                raise WorkspaceError("The new personal file changed before publication.")
        except BaseException:
            if db.in_transaction:
                _discard(path, created)
            raise
        # The context commits both inserts together. If commit itself fails,
        # preserve the file for recovery rather than assume it was rolled back.
