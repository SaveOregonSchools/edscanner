"""Persist user attribution in the job transaction and verify it at worker boundaries."""
from contextlib import contextmanager
from contextvars import ContextVar
import sqlite3

from flask import g, has_request_context

import common
import ed_auth
from workspace.migrate import SEARCH, GUIDED, PROFILE, CONTRACT, DISCOVERY, SYNC, TABLES
from workspace import workspaces as ws

_district = ContextVar("district_job", default=None)
_inherited = ContextVar("guided_owner", default=None)
ITEMS = {SEARCH: "search_run_items", PROFILE: "profile_discovery_run_items",
         DISCOVERY: "board_discovery_run_items", SYNC: "board_sync_run_items"}


class QuotaExceeded(ValueError):
    pass


def ordinary():
    return has_request_context() and g.get("identity") is not None and g.identity.role == "User"


def _bounded_search(conn, job):
    return conn.execute("""
        SELECT 1 FROM search_runs WHERE id=? AND search_method='crawler' AND search_provider='crawler'
        AND max_workers=1 AND max_districts BETWEEN 1 AND 3 AND max_pages_per_district BETWEEN 1 AND 5
        AND debug_logging=0 AND adaptive_enabled=0 AND follow_depth=0
    """, (job,)).fetchone() is not None


def record(conn, kind, job, *, scheduled=False):
    # The installation marker also protects against an unconfigured offline CLI
    # accidentally creating anonymous jobs on a protected database.
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='ed_job_owners'").fetchone():
        if ed_auth.protected_mode():
            raise PermissionError("Missing protected job ledger.")
        return
    if scheduled and kind == SYNC:
        conn.execute("INSERT INTO ed_job_owners(kind,job,role) VALUES (?,?,'system')", (kind, job))
        return
    parent = _inherited.get()
    if parent and kind in (SEARCH, PROFILE):
        check_guided_step()
        actor, key = parent
    elif has_request_context() and g.get("identity") and g.get("workspace"):
        actor, key = g.identity, g.workspace.stem
    else:
        raise PermissionError("A verified owner is required.")
    if actor.role == "User":
        if kind != SEARCH or not _bounded_search(conn, job):
            raise PermissionError("Research limits exceeded.")
        # The run insert already holds SQLite's writer reservation. A simultaneous
        # submission cannot pass the same quota while this one is uncommitted.
        if conn.execute("""
            SELECT 1 FROM ed_job_owners o JOIN search_runs r ON r.id=o.job
            WHERE o.uuid=? AND o.kind=? AND r.status IN ('queued','running','staging')
        """, (actor.user_id, SEARCH)).fetchone():
            raise QuotaExceeded("Finish or cancel your current search before starting another.")
        personal, total = conn.execute("""
            SELECT sum(uuid=?),count(*) FROM ed_job_owners
            WHERE kind=? AND role='User' AND created > unixepoch()-3600
        """, (actor.user_id, SEARCH)).fetchone()
        if (personal or 0) >= 6 or total >= 30:
            raise QuotaExceeded("Hourly research limit reached. Try again later.")
    conn.execute("""INSERT INTO ed_job_owners(kind,job,uuid,workspace,role,login)
                    VALUES (?,?,?,?,?,?)""", (kind, job, actor.user_id, key, actor.role, actor.session_id))


def scope(kind):
    """SQL predicate and arguments for web listings. System syncs are shared among Admins."""
    if not has_request_context() or not g.get("identity"):
        return "1", ()
    system = " OR role='system'" if kind == SYNC and g.identity.role == "Admin" else ""
    return (f"id IN (SELECT job FROM ed_job_owners WHERE kind=? AND ((uuid=? AND workspace=?){system}))",
            (kind, g.identity.user_id, g.workspace.stem))


def owned(conn, kind, job):
    where, args = scope(kind)
    return bool(conn.execute(f"SELECT 1 FROM {kind} WHERE id=? AND {where}", (job, *args)).fetchone())


def recent(conn, kind, count):
    where, args = scope(kind)
    return conn.execute(f"SELECT * FROM {kind} WHERE {where} ORDER BY id DESC LIMIT ?", (*args, count)).fetchall()


def resume_guided(conn, job):
    """Only an owner explicitly continuing a paused stage can bind a fresh login."""
    if has_request_context() and g.get("identity"):
        if g.identity.role != "Admin" or conn.execute("""
            UPDATE ed_job_owners SET role=?,login=? WHERE uuid=? AND workspace=? AND kind=? AND job=?
        """, (g.identity.role, g.identity.session_id, g.identity.user_id, g.workspace.stem,
              GUIDED, job)).rowcount != 1:
            raise PermissionError("Missing Guided Search owner.")


@contextmanager
def district_work(kind, job):
    # Thread pools do not inherit request context. Bind only this task's ID.
    token = _district.set((kind, job) if ed_auth.protected_mode() else None)
    try:
        checkpoint()
        yield
    finally:
        _district.reset(token)


def checkpoint():
    task = _district.get()
    if task and not check(*task):
        raise PermissionError("Research access expired.")


def check_guided_step():
    binding = _inherited.get()
    if binding and not ed_auth.is_active(binding[0]):
        raise PermissionError("Guided Search access expired.")


def _binding(conn, kind, job):
    row = conn.execute("SELECT * FROM ed_job_owners WHERE kind=? AND job=?", (kind, job)).fetchone()
    if not row:
        return None
    if not conn.execute(f"SELECT 1 FROM {kind} WHERE id=? AND status!='cancelled'", (job,)).fetchone():
        return None
    if kind == SYNC and row["role"] == "system" and conn.execute(
        "SELECT 1 FROM board_sync_schedule_events WHERE board_sync_run_id=?", (job,)
    ).fetchone():
        return "system"
    actor = ed_auth.identity_from_job(row["uuid"], row["role"], row["login"])
    if not actor or (actor.role == "User" and (kind != SEARCH or not _bounded_search(conn, job))):
        return None
    if ws.personal_path(common.DB_PATH, actor.user_id).stem != row["workspace"]:
        return None
    return actor, row["workspace"]


def _stop(kind, job):
    now = common.utc_now_iso()
    with common.connect_db() as conn:
        conn.execute(f"""UPDATE {kind} SET cancel_requested=1, status='cancelled', finished_at=?,
                      error_message='Access could not be confirmed. Completed work retained.'
                      WHERE id=? AND status NOT IN ('completed','cancelled','failed','interrupted')""",
                     (now, job))
        if kind in ITEMS:
            conn.execute(f"""UPDATE {ITEMS[kind]} SET status='cancelled', finished_at=?
                         WHERE run_id=? AND status='queued'""", (now, job))


def check(kind, job):
    """No successful-grant cache. Return False after revocation, damaged state or outage."""
    if not ed_auth.protected_mode():
        return True
    if kind not in TABLES:
        return False
    try:
        with common.connect_db() as conn:
            binding = _binding(conn, kind, job)
        if binding == "system" or (binding and ed_auth.is_active(binding[0])):
            return True
    except (OSError, sqlite3.Error, ws.WorkspaceError, ValueError):
        pass
    _stop(kind, job)
    return False


def limited_run(run_id):
    if not ed_auth.protected_mode():
        return False
    with common.connect_db() as conn:
        row = conn.execute("SELECT role FROM ed_job_owners WHERE kind=? AND job=?", (SEARCH, run_id)).fetchone()
    return not row or row[0] != "Admin"


@contextmanager
def guided_owner(job):
    """Children created by the orchestrator inherit the verified initiating session."""
    if not check(GUIDED, job):
        yield False
        return
    binding = None
    if ed_auth.protected_mode():
        with common.connect_db() as conn:
            binding = _binding(conn, GUIDED, job)
        if not binding:
            yield False
            return
    token = _inherited.set(binding)
    try:
        yield True
        if binding and not ed_auth.is_active(binding[0]):
            _stop(GUIDED, job)
    finally:
        _inherited.reset(token)
