"""EdScanner's closed route/method matrix and private object checks."""
import os
import sqlite3
import threading
from collections import deque
from time import monotonic

from flask import abort, g, request

import common
import ed_auth
import job_access as jobs
from workspace import provision as provision_client, workspaces as ws

USER_GET = frozenset("""
    index help_index help_topic_page districts_page search_page search_profiles_page contracts_page
    archived_contract_document archived_contract_text history_page run_detail export_run
    boards.overview boards.sources boards.export_sources boards.meetings boards.export_meetings
    boards.meeting_detail boards.document_file boards.document_version_file boards.meeting_version_snapshot
    boards.search boards.export_search
""".split())
USER_POST = frozenset("run_search_route cancel_run history_action".split())
ADMIN_GET = USER_GET.union("""
    import_page settings_page contract_discovery_run_detail export_contract_discovery_run
    contract_discovery_debug_log_file profile_discovery_run_detail profile_discovery_debug_log_file
    debug_log_file guided_search.index guided_search.detail guided_search.scope_count guided_search.debug_log
    boards.manual_source boards.discovery boards.sync boards.schedules boards.schedule_new boards.schedule_edit
    boards.discovery_run_detail boards.export_discovery_run boards.sync_run_detail boards.export_sync_run
    boards.discovery_run_log boards.sync_run_log boards.runs
""".split())
ADMIN_POST = USER_POST.union("""
    import_page settings_page contracts_page cancel_contract_discovery_run review_contract_package
    search_profiles_page cancel_profile_discovery_run guided_search.index guided_search.clarify
    guided_search.start guided_search.cancel guided_search.retry_ai guided_search.continue_plan
    guided_search.summarize guided_search.add_query boards.manual_source boards.discovery boards.sync
    boards.schedule_new boards.schedule_edit boards.schedule_toggle boards.cancel_discovery_run boards.cancel_sync_run
""".split())

JOBS = {
    jobs.SEARCH: "run_detail cancel_run debug_log_file export_run history_action",
    jobs.PROFILE: "profile_discovery_run_detail cancel_profile_discovery_run profile_discovery_debug_log_file",
    jobs.CONTRACT: "contract_discovery_run_detail cancel_contract_discovery_run export_contract_discovery_run contract_discovery_debug_log_file",
    jobs.DISCOVERY: "boards.discovery_run_detail boards.export_discovery_run boards.cancel_discovery_run boards.discovery_run_log",
    jobs.SYNC: "boards.sync_run_detail boards.export_sync_run boards.cancel_sync_run boards.sync_run_log",
}
KINDS = {endpoint: kind for kind, endpoints in JOBS.items() for endpoint in endpoints.split()}
_rates = {}
_lock = threading.Lock()


def validate_installation():
    base = common.DB_PATH
    if ed_auth.protected_mode():
        if os.environ.get("EDSCANNER_DB_PATH") != str(base) or not provision_client.configured_socket():
            raise ed_auth.ConfigurationError("Set an absolute database path and provision socket.")
        ws.require_base(base)
        ws.check_path(ws.map_path(base), private=True)
        ws.check_path(ws.users_dir(base), directory=True, private=True)
    else:
        if os.path.lexists(ws.map_path(base)) or os.path.lexists(ws.users_dir(base)):
            raise ed_auth.ConfigurationError("Protected installations cannot run standalone.")
        if base.is_file():
            with ws.readonly(base) as db:
                if db.execute("""SELECT 1 FROM sqlite_master WHERE name IN
                                 ('ed_installation','ed_job_owners','owner','bindings')""").fetchone():
                    raise ed_auth.ConfigurationError("Protected database in standalone mode.")


def _limit(identity):
    # One application process. The separate persistent search-start quota lives
    # inside the transaction which creates the run.
    heavy = request.endpoint.startswith(("boards.export", "export_"))
    key = (identity.user_id, heavy)
    with _lock:
        now = monotonic()
        window = _rates.setdefault(key, deque())
        while window and window[0] <= now - 60:
            window.popleft()
        if len(window) >= (5 if heavy else 120):
            abort(429)
        window.append(now)


def authorize(identity):
    admin = identity is None or identity.role == "Admin"
    if request.method == "POST":
        allowed = ADMIN_POST if admin else USER_POST
    else:
        allowed = ADMIN_GET if admin else USER_GET
    if request.endpoint not in allowed:
        abort(403)
    if not admin:
        _limit(identity)
        if len(request.query_string) > 8192 or (request.content_length or 0) > 16384:
            abort(413)
        if any(len(v) > 500 for v in request.args.values()):
            abort(400)


def provision(identity):
    if not identity:
        return
    base = common.DB_PATH
    try:
        if request.method == "GET" and provision_client.missing_binding(base, identity.user_id):
            provision_client.request_workspace(provision_client.configured_socket(), identity)
        g.workspace = ws.personal_path(base, identity.user_id)
    except (ws.WorkspaceError, sqlite3.Error, OSError):
        abort(503, "Private workspace unavailable. Contact the administrator.")
    args = request.view_args or {}
    if "run_id" in args or "session_id" in args:
        kind = jobs.GUIDED if request.blueprint == "guided_search" else KINDS.get(request.endpoint)
        job = args.get("session_id", args.get("run_id"))
        with common.connect_db() as db:
            if not kind or not jobs.owned(db, kind, job):
                abort(404)
    if request.endpoint == "review_contract_package":
        with common.connect_db() as db:
            row = db.execute("SELECT discovery_run_id FROM district_contract_packages WHERE id=?",
                             (args["package_id"],)).fetchone()
            if not row or not jobs.owned(db, jobs.CONTRACT, row[0]):
                abort(404)
    if request.endpoint in {"archived_contract_document", "archived_contract_text"} and identity.role == "User":
        with common.connect_db() as db:
            if not db.execute("""SELECT 1 FROM district_contract_documents d JOIN district_contract_packages p
                                 ON p.id=d.package_id WHERE d.id=? AND p.review_status!='rejected'""",
                              (args["document_id"],)).fetchone():
                abort(404)
