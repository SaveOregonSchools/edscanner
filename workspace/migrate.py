"""Offline installation and explicit, per-job migration. No automatic owner inference."""
import argparse
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from . import provision_store, workspaces as ws

SEARCH = "search_runs"
GUIDED = "guided_search_sessions"
PROFILE = "profile_discovery_runs"
CONTRACT = "contract_discovery_runs"
DISCOVERY = "board_discovery_runs"
SYNC = "board_sync_runs"
TABLES = (SEARCH, GUIDED, PROFILE, CONTRACT, DISCOVERY, SYNC)


def prepare(base: Path, history: Path, *, new=False):
    """Migrate a stopped, backed up installation exactly once."""
    from common import init_db

    if not base.is_absolute() or base.resolve() != base or not history.is_absolute():
        raise ws.WorkspaceError("Use absolute paths without links.")
    ws.check_path(base.parent, directory=True, private=True)
    ws.check_path(history.parent, directory=True, private=True)
    if base.parent in history.parents or history.parent in base.parents:
        raise ws.WorkspaceError("Use separate directories for research and ownership history.")
    for path in (base, history, ws.map_path(base)):
        ws.check_closed(path)
    if any(os.path.lexists(p) for p in (history, ws.map_path(base), ws.users_dir(base))):
        raise ws.WorkspaceError("Existing installation artifacts. Reconcile before proceeding.")
    if new:
        os.close(provision_store.exclusive(base))
        init_db(base)
    ws.check_path(base, private=True)
    with ws.readonly(base, offline=True) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name IN ('ed_installation','ed_job_owners','owner')").fetchone():
            raise ws.WorkspaceError("Already initialized or wrong database.")
        for table in (*TABLES, "districts", "search_results", "guided_search_child_runs"):
            db.execute(f"SELECT id FROM {table} LIMIT 0")
        for table in TABLES:
            if db.execute(f"""SELECT 1 FROM {table} WHERE status IN
                    ('staging','running','queued','planning','profiling','searching','evaluating',
                     'replanning','summarizing') LIMIT 1""").fetchone():
                raise ws.WorkspaceError("Drain or reconcile unfinished work before cutover.")
    with closing(provision_store.connect(base)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE ed_installation (base TEXT PRIMARY KEY)")
        db.execute("INSERT INTO ed_installation VALUES (?)", (str(base),))
        db.execute("""CREATE TABLE ed_job_owners (
            kind TEXT NOT NULL, job INTEGER NOT NULL, uuid TEXT, workspace TEXT, role TEXT, login TEXT,
            created INTEGER NOT NULL DEFAULT (unixepoch()),
            PRIMARY KEY(kind,job),
            CHECK ((uuid IS NULL AND workspace IS NULL) OR (uuid IS NOT NULL AND workspace IS NOT NULL))
        )""")
        db.execute("CREATE INDEX ed_by_owner ON ed_job_owners(uuid,workspace,kind,created)")
        for table in TABLES:
            db.execute(f"INSERT INTO ed_job_owners(kind,job) SELECT ?,id FROM {table}", (table,))
        # The scheduler already persisted an independent durable event for each system job.
        db.execute("""UPDATE ed_job_owners SET role='system' WHERE kind=?
                      AND job IN (SELECT board_sync_run_id FROM board_sync_schedule_events)""", (SYNC,))
    provision_store.seed(base, history)


def assign(base, history, kind, job, uuid):
    """Associate one reviewed historical job with an existing verified owner."""
    if kind not in TABLES:
        raise ValueError("Invalid kind")
    ws.check_uuid(uuid)
    provision_store.verify(base, history)
    key = ws.personal_path(base, uuid).stem
    with closing(provision_store.connect(base)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if kind in (SEARCH, PROFILE) and db.execute(
            "SELECT 1 FROM guided_search_child_runs WHERE child_type=? AND child_run_id=?",
            ("search" if kind == SEARCH else "profile_discovery", job),
        ).fetchone():
            raise ws.WorkspaceError("Assign the parent Guided Search with its children together.")
        jobs = [(kind, job)]
        if kind == GUIDED:
            for child_type, child_id in db.execute(
                "SELECT child_type, child_run_id FROM guided_search_child_runs WHERE session_id=?", (job,)
            ):
                jobs.append(({"search": SEARCH, "profile_discovery": PROFILE}[child_type], child_id))
        for table, job_id in jobs:
            row = db.execute(f"SELECT status FROM {table} WHERE id=?", (job_id,)).fetchone()
            if not row or db.execute(
                """UPDATE ed_job_owners SET uuid=?,workspace=? WHERE kind=? AND job=?
                   AND uuid IS NULL AND role IS NULL""", (uuid, key, table, job_id)
            ).rowcount != 1:
                raise ws.WorkspaceError("Missing or already claimed job. No changes applied.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["prepare", "inventory", "assign"])
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--history", type=Path, required=True)
    parser.add_argument("--new", action="store_true", help="Create a new empty installation")
    parser.add_argument("--kind", choices=TABLES)
    parser.add_argument("--job", type=int)
    parser.add_argument("--confirmed-owner", help="Verified UserMgr UUID, includes all Guided Search children")
    args = parser.parse_args()
    if args.command == "prepare":
        prepare(args.database, args.history, new=args.new)
    elif args.command == "assign":
        if not (args.confirmed_owner and args.kind and args.job):
            parser.error("Supply --confirmed-owner, --kind and --job after verifying ownership.")
        assign(args.database, args.history, args.kind, args.job, args.confirmed_owner)
    else:
        provision_store.verify(args.database, args.history)
        with ws.readonly(args.database, offline=True) as db:
            for kind, job in db.execute(
                "SELECT kind,job FROM ed_job_owners WHERE uuid IS NULL AND role IS NULL ORDER BY kind,job"
            ):
                print(kind, job)


if __name__ == "__main__":
    main()
