"""Full EdScanner routes on disposable data, with no paid services or web requests."""
import importlib.util
import os
import secrets
import socket
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from bs4 import BeautifulSoup

import access_policy
import common
import ed_auth
import job_access as jobs
from board import scheduler, storage
from tests.auth_support import protected_env, request_options
from usermgr_client import SessionIdentity, Revalidator
from workspace import migrate, provision, provision_store, workspaces
from search_engine import create_search_run, execute_search_run


def actor(role="User"):
    return SessionIdentity(str(uuid4()), role, "edscanner", secrets.token_urlsafe(32))


class ProtectedApp(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.db = root / "research" / "fixture.db"
        self.ledger = root / "ledger" / "history.db"
        for directory in (self.db.parent, self.ledger.parent):
            directory.mkdir(mode=0o700)
        self.enterContext(patch.object(common, "DB_PATH", self.db))
        self.enterContext(patch.object(common, "ensure_directories"))
        self.enterContext(patch.object(common, "configure_logging"))
        self.enterContext(patch.object(ed_auth, "_gateway", None))
        self.enterContext(patch.object(socket, "AF_UNIX", 1, create=True))
        self.enterContext(patch.dict(os.environ, {"EDSCANNER_ACCESS_MODE": "standalone",
                                                 "EDSCANNER_DISABLE_WORKER": "1"}))
        os.environ.pop("SSLKEYLOGFILE", None)
        self.db.touch(mode=0o600)
        common.init_db()
        now = common.utc_now_iso()
        with common.connect_db() as conn:
            conn.execute("""INSERT INTO districts(agency_name,state,website_normalized,has_searchable_website,
                            created_at,updated_at) VALUES ('Shared District','OR','https://test.invalid/',1,?,?)""",
                         (now, now))
        self.legacy = create_search_run("unclaimed historical data", status="completed")
        migrate.prepare(self.db, self.ledger)
        os.environ.update(protected_env(root), EDSCANNER_DB_PATH=str(self.db),
                          EDSCANNER_PROVISION_SOCKET=str(Path(root.anchor) / "provision.sock"))
        self.alice, self.bob, self.admin, self.other_admin = actor(), actor(), actor("Admin"), actor("Admin")
        self.active = {self.alice, self.bob, self.admin, self.other_admin}
        self.checks = self.enterContext(patch.object(Revalidator, "is_active", side_effect=self.active.__contains__))
        self.enterContext(patch.object(provision, "request_workspace", side_effect=self.provision))
        spec = importlib.util.spec_from_file_location("ed_test", Path(__file__).resolve().parents[1] / "app.py")
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.app = self.module.app
        self.app.testing = True
        self.clients = {}
        self.queued = self.enterContext(patch.object(self.module, "enqueue_search_run"))

    def provision(self, path, user):
        provision_store.provision_once(self.db, self.ledger, user.user_id, lambda: user in self.active)

    def get(self, user, path="/"):
        return self.clients.setdefault(user, self.app.test_client()).get(path, **request_options(user))

    def post(self, user, path, **data):
        page = self.get(user, "/search")
        self.assertEqual(page.status_code, 200)
        token = BeautifulSoup(page.data, "html.parser").select_one('[name="csrf_token"]')["value"]
        return self.clients[user].post(path, data={"csrf_token": token, **data}, **request_options(user))

    def run_job(self, user, text):
        response = self.post(user, "/search/run", query_text=text)
        self.assertEqual(response.status_code, 302, response.data)
        self.assertRegex(response.location, r"/edscanner/runs/[0-9]+$")
        return int(response.location.rsplit("/", 1)[-1])

    def test_permission_matrix_matches_every_registered_route(self):
        for rule in self.app.url_map.iter_rules():
            if rule.endpoint == "static":
                continue
            for method, endpoints in (("GET", access_policy.ADMIN_GET), ("POST", access_policy.ADMIN_POST)):
                self.assertEqual(method in rule.methods, rule.endpoint in endpoints, (rule, method))
        for url in ("/", "/help", "/districts", "/contracts", "/search-profiles", "/history",
                    "/school-boards", "/school-boards/meetings", "/school-boards/search"):
            self.assertEqual(self.get(self.alice, url).status_code, 200, url)
        for url in ("/settings", "/import", "/guided-search/", "/guided-search/scope-count",
                    "/school-boards/schedules", "/school-boards/runs", "/school-boards/sync",
                    "/school-boards/sources/manual?district_id=1"):
            self.assertEqual(self.get(self.alice, url).status_code, 403, url)
            self.assertEqual(self.get(self.admin, url).status_code, 200, url)
        for url in ("/settings", "/import", "/guided-search/", "/contracts", "/search-profiles",
                    "/school-boards/sync", "/school-boards/discover", "/school-boards/schedules/1/toggle"):
            self.assertEqual(self.post(self.alice, url).status_code, 403, url)
        self.assertNotIn(b"unclaimed historical", self.get(self.admin, "/history").data)
        self.assertIn(b"Shared District", self.get(self.alice, "/districts").data)
        self.assertEqual(self.app.test_client().get("/").status_code, 403)

    def test_simultaneous_private_searches_and_restoration(self):
        with ThreadPoolExecutor(2) as pool:
            first, second = pool.map(lambda item: self.run_job(*item),
                                     [(self.alice, "alpha private"), (self.bob, "beta private")])
        self.assertNotEqual(first, second)
        for user in (self.bob, self.admin):
            for path in ("/", "/search", "/history", "/history?view=all"):
                self.assertNotIn(b"alpha private", self.get(user, path).data)
            for suffix in ("", "/export.csv"):
                self.assertEqual(self.get(user, f"/runs/{first}{suffix}").status_code, 404)
            self.assertEqual(self.post(user, f"/runs/{first}/cancel").status_code, 404)
            self.assertEqual(self.post(user, f"/runs/{first}/history", action="save").status_code, 404)
        self.assertEqual(self.post(self.alice, f"/runs/{first}/history", action="save").status_code, 302)
        self.assertEqual(self.post(self.alice, f"/runs/{first}/history", action="archive").status_code, 302)
        self.assertNotIn(b"alpha private", self.get(self.alice, "/").data)
        self.assertIn(b"alpha private", self.get(self.alice, "/history?view=saved").data)
        self.assertEqual(self.post(self.alice, f"/runs/{first}/cancel").status_code, 302)
        self.active.remove(self.alice)
        self.assertEqual(self.get(self.alice, "/history").status_code, 403)
        restored = replace(self.alice, session_id=secrets.token_urlsafe(32))
        self.active.add(restored)
        self.assertIn(b"alpha private", self.get(restored, "/history?view=archive").data)
        self.assertEqual(self.get(restored, f"/runs/{first}/export.csv").status_code, 200)
        self.assertIn(b"cancelled", self.get(restored, f"/runs/{first}").data.lower())

    def test_admission_and_worker_revocation(self):
        for form in ({"search_method": "brave"}, {"search_method": "hybrid"},
                     {"search_method": "district_search_browser"}, {"max_districts": 4},
                     {"max_pages_per_district": 6}, {"max_workers": 2}, {"debug_logging": 1}):
            self.assertEqual(self.post(self.alice, "/search/run", query_text="x", **form).status_code, 403)
        self.queued.assert_not_called()
        run = self.run_job(self.alice, "funding")
        self.assertEqual(self.post(self.alice, "/search/run", query_text="overlap").status_code, 429)
        self.assertTrue(jobs.check(jobs.SEARCH, run))
        def revoke(*args, **kwargs):
            self.active.remove(self.alice)
            self.assertTrue(kwargs["cancel_requested"]())
            return []
        with patch("search_engine.search_district", side_effect=revoke) as fake:
            execute_search_run(run)
            fake.assert_called_once()
            self.assertTrue(fake.call_args.args[2].limited)
        with common.connect_db() as conn:
            self.assertEqual(conn.execute("SELECT status FROM search_runs WHERE id=?", (run,)).fetchone()[0], "cancelled")
        self.active.add(self.alice)
        for _ in range(5):
            job = self.run_job(self.alice, "one")
            self.post(self.alice, f"/runs/{job}/cancel")
        self.assertEqual(self.post(self.alice, "/search/run", query_text="seven").status_code, 429)

    def test_guided_child_inherits_admin_owner(self):
        with patch("guided_search.web.local_llm_is_configured", return_value=True), \
                patch("guided_search.web.enqueue_guided_search"):
            response = self.post(self.admin, "/guided-search/", objective="Find community school programs.",
                                 states="OR", max_districts=1, strategy_mode="balanced")
        self.assertEqual(response.status_code, 302)
        job = int(response.location.rsplit("/", 1)[1])
        with jobs.guided_owner(job) as allowed:
            self.assertTrue(allowed)
            child = create_search_run("private child")
        self.assertEqual(self.get(self.other_admin, f"/guided-search/{job}").status_code, 404)
        self.assertNotIn(b"community school programs", self.get(self.other_admin, "/guided-search/").data)
        self.assertEqual(self.get(self.other_admin, f"/runs/{child}").status_code, 404)
        self.assertEqual(self.get(self.admin, f"/runs/{child}").status_code, 200)
        self.active.remove(self.admin)
        self.assertFalse(jobs.check(jobs.SEARCH, child))
        self.assertFalse(jobs.check(jobs.GUIDED, job))

    def test_system_scheduler_independent_of_login(self):
        source = storage.upsert_board_source(1, {"platform": "boardbook", "source_status": "working",
            "source_url": "https://meetings.boardbook.org/Public/Organization/777",
            "organization_external_id": "777", "confidence": 99})
        scheduler.create_schedule(board_source_id=source["id"], frequency="daily", hour_24=8, minute=0,
                                  now=datetime(2026, 1, 1, 7))
        queued = []
        now = datetime(2026, 1, 1, 9)
        scheduler.dispatch_due_schedules(queued.append, now=now)
        scheduler.dispatch_due_schedules(queued.append, now=now)
        self.assertEqual(len(queued), 1)
        self.active.clear()
        self.assertTrue(jobs.check(jobs.SYNC, queued[0]))
        self.checks.assert_not_called()

    def test_no_silent_workspace_replacement_or_legacy_claim(self):
        self.assertEqual(self.get(self.alice).status_code, 200)
        self.assertEqual(self.get(self.alice, f"/runs/{self.legacy}").status_code, 404)
        migrate.assign(self.db, self.ledger, jobs.SEARCH, self.legacy, self.alice.user_id)
        self.assertIn(b"unclaimed historical", self.get(self.alice, "/history").data)
        self.get(self.bob)
        with self.assertRaises(workspaces.WorkspaceError):
            migrate.assign(self.db, self.ledger, jobs.SEARCH, self.legacy, self.bob.user_id)
        path = workspaces.personal_path(self.db, self.alice.user_id)
        path.rename(path.with_suffix(".saved"))
        self.assertEqual(self.get(self.alice).status_code, 503)
        self.assertFalse(path.exists())
        self.assertEqual(self.get(self.admin).status_code, 503)
        path.write_bytes(b"corrupt")
        self.assertEqual(self.get(self.alice).status_code, 503)
        self.assertEqual(path.read_bytes(), b"corrupt")

    def test_shared_directory_hides_other_admin_scan_and_profile_errors(self):
        with patch.object(self.module, "enqueue_profile_discovery_run"):
            response = self.post(self.admin, "/search-profiles", test_query="administrator-only")
        self.assertEqual(response.status_code, 302)
        path = response.location.removeprefix("/edscanner")
        self.assertEqual(self.get(self.other_admin, path).status_code, 404)
        self.assertEqual(self.post(self.other_admin, path + "/cancel").status_code, 404)
        now = common.utc_now_iso()
        with common.connect_db() as conn:
            conn.execute("""INSERT INTO district_search_profiles
                (district_id,profile_status,error_message,last_discovered_at,created_at,updated_at)
                VALUES (1,'error','sensitive test URL',?,?,?)""", (now, now, now))
        for url in (path, "/search-profiles"):
            self.assertNotIn(b"sensitive test URL", self.get(self.admin, url).data)
        with patch.object(self.module, "enqueue_contract_discovery_run"):
            contract = self.post(self.admin, "/contracts", states="OR")
        self.assertEqual(contract.status_code, 302)
        path = contract.location.removeprefix("/edscanner")
        self.assertEqual(self.get(self.admin, path).status_code, 200)
        for suffix in ("", "/debug-log", "/export.csv"):
            self.assertEqual(self.get(self.other_admin, path + suffix).status_code, 404)
        self.assertEqual(self.post(self.other_admin, path + "/cancel").status_code, 404)
        self.assertTrue(jobs.check(jobs.CONTRACT, 1))
        self.active.remove(self.admin)
        self.assertFalse(jobs.check(jobs.CONTRACT, 1))
        from site_search_discovery import _save_profile_result
        self.active.add(self.admin)
        with jobs.district_work(jobs.PROFILE, 1):
            self.active.remove(self.admin)
            with self.assertRaises(PermissionError):
                _save_profile_result(1, {"profile_status":"error"})
        with common.connect_db() as db:
            self.assertEqual(db.execute("SELECT error_message FROM district_search_profiles").fetchone()[0],
                             "sensitive test URL")

    def test_public_export_discards_technical_diagnostics_and_temp_file(self):
        source = storage.upsert_board_source(1, {
            "platform": "boardbook", "source_status": "error", "error_message": "private endpoint",
            "source_url": "https://meetings.boardbook.org/Public/Organization/777",
            "organization_external_id": "777", "confidence": 99})
        with common.connect_db() as db:
            db.execute("UPDATE board_sources SET error_message='private endpoint' WHERE id=?", (source["id"],))
        with TemporaryDirectory() as folder, patch.object(common, "EXPORTS_DIR", Path(folder)):
            export = self.get(self.alice, "/school-boards/sources/export.csv")
            self.assertEqual(export.status_code, 200)
            self.assertIn(b"Shared District", export.data)
            self.assertNotIn(b"private endpoint", export.data)
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_reject_protected_data_in_standalone(self):
        with patch.object(ed_auth, "_gateway", None), patch.dict(os.environ, {"EDSCANNER_ACCESS_MODE":"standalone"}):
            with self.assertRaises(ed_auth.ConfigurationError):
                access_policy.validate_installation()

    def test_elsi_import_revalidates_before_commit_and_rolls_back(self):
        with TemporaryDirectory() as folder, patch.object(common, "IMPORTS_DIR", Path(folder)), \
                patch.object(self.module, "IMPORTS_DIR", Path(folder)), patch("import_districts.configure_logging"):
            source = Path(folder) / "districts.csv"
            source.write_text("NCES ELSI test fixture\n"
                "Agency ID NCES,Agency Name,Location State Abbr,Agency Type,Website,Total Students (Excludes AE)\n"
                "4100001,Fixture School District,OR,Regular,school.example,310\n", encoding="utf-8")
            self.assertEqual(self.post(self.alice, "/import", source_file=source.name).status_code, 403)
            with patch.object(ed_auth, "is_active", side_effect=[True, False]) as recheck:
                self.assertEqual(self.post(self.admin, "/import", source_file=source.name).status_code, 403)
                self.assertEqual(recheck.call_count, 2)
            self.assertNotIn(b"Fixture School District", self.get(self.alice, "/districts").data)
            for _ in range(2):
                result = self.post(self.admin, "/import", source_file=source.name)
                self.assertEqual(result.status_code, 200)
            self.assertIn(b"Fixture School District", self.get(self.alice, "/districts").data)
            with common.connect_db() as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM districts WHERE agency_id_nces='4100001'").fetchone()[0], 1)

    def test_older_map_and_history_cannot_replace_workspace_with_existing_jobs(self):
        mapping = workspaces.map_path(self.db)
        old_map, old_history = mapping.read_bytes(), self.ledger.read_bytes()
        self.run_job(self.alice, "newer research")
        personal = workspaces.personal_path(self.db, self.alice.user_id)
        personal.rename(self.db.parent / "preserved-personal.db")
        mapping.write_bytes(old_map)
        self.ledger.write_bytes(old_history)
        self.assertEqual(self.get(self.alice).status_code, 503)
        self.assertFalse(list(workspaces.users_dir(self.db).iterdir()))
