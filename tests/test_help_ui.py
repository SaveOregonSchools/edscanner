from __future__ import annotations

import importlib
import os
import sys
import unittest
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from unittest.mock import patch

from bs4 import BeautifulSoup

import common
from common import init_db
from help_content import HELP_TOPICS


os.environ["EDSCANNER_DISABLE_WORKER"] = "1"
os.environ["EDSCANNER_ACCESS_MODE"] = "standalone"


class HelpAndHomeRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        handle = NamedTemporaryFile(suffix=".db", delete=False)
        self.db_path = Path(handle.name)
        handle.close()
        self.import_temp = TemporaryDirectory()
        self.imports_dir = Path(self.import_temp.name)

        self.db_patch = patch.object(common, "DB_PATH", self.db_path)
        self.imports_patch = patch.object(common, "IMPORTS_DIR", self.imports_dir)
        self.db_patch.start()
        self.imports_patch.start()
        init_db(self.db_path)

        if "app" not in sys.modules:
            self.app_module = importlib.import_module("app")
        else:
            self.app_module = sys.modules["app"]
        self.app_imports_patch = patch.object(self.app_module, "IMPORTS_DIR", self.imports_dir)
        self.app_imports_patch.start()
        self.app_module.app.config.update(TESTING=True, SECRET_KEY="help-ui-tests")
        self.client = self.app_module.app.test_client()

    def tearDown(self) -> None:
        self.app_imports_patch.stop()
        self.imports_patch.stop()
        self.db_patch.stop()
        self.import_temp.cleanup()
        self.db_path.unlink(missing_ok=True)

    def test_home_uses_module_cards_and_keeps_header_navigation_small(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")

        self.assertEqual(soup.h1.get_text(strip=True), "Research Console")
        self.assertEqual(soup.select_one("#module-search")["aria-keyshortcuts"], "/")
        groups = soup.select(".module-columns > [data-group]")
        self.assertEqual(len(groups), 5)
        for group in groups:
            key = group["data-group"]
            count = len(group.select(".module-button"))
            self.assertEqual(int(soup.select_one(f'[data-filter="{key}"] span').text), count)
        modules = soup.select(".module-button")
        self.assertEqual(int(soup.select_one('[data-filter="all"] span').text), len(modules))
        module_labels = {link.strong.get_text(" ", strip=True) for link in modules}
        self.assertTrue(
            {
                "Search Profiles",
                "Search Websites",
                "Search History",
                "Guided District Search",
                "Import Districts",
                "Discover Sources",
                "Sync Meetings",
                "Search Board Content",
                "Monitoring Schedules",
                "Discover Contracts",
            }.issubset(module_labels)
        )

        main_nav = soup.select_one('nav[aria-label="Main navigation"]')
        self.assertIsNotNone(main_nav)
        direct_links = [link.get_text(" ", strip=True) for link in main_nav.find_all("a", recursive=False)]
        self.assertEqual(direct_links, ["Modules", "Search", "Boards", "Help"])
        self.assertEqual(soup.select_one(".user-role").text, "Standalone")
        self.assertIsNone(soup.select_one(".user-menu"))
        self.assertEqual(len(soup.select("[data-view]")), 2)

        for link in modules:
            with self.subTest(module=link.strong.text):
                page = self.client.get(link["href"], follow_redirects=True)
                self.assertEqual(page.status_code, 200)
                body = BeautifulSoup(page.data, "html.parser")
                self.assertEqual(len(body.select("h1")), 1)
                for form in body.select("form[method=post]"):
                    tokens = form.select("input[name=csrf_token]")
                    self.assertEqual(len(tokens), 1)
                    self.assertTrue(tokens[0]["value"])
                self.assertFalse(body.select("form[method=get] input[name=csrf_token]"))
                for submit in body.select("button[formmethod=post]"):
                    self.assertEqual(submit["name"], "csrf_token")
                    self.assertTrue(submit["value"])

    def test_help_center_and_every_topic_render(self):
        index_response = self.client.get("/help")
        self.assertEqual(index_response.status_code, 200)
        self.assertIn("Help Center", index_response.get_data(as_text=True))

        for slug, topic in HELP_TOPICS.items():
            with self.subTest(slug=slug):
                response = self.client.get(f"/help/{slug}")
                self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
                self.assertIn(str(topic["title"]), response.get_data(as_text=True))
        self.assertEqual(self.client.get("/help/not-a-topic").status_code, 404)

    def test_import_page_explains_nces_scan_and_zip_extraction(self):
        (self.imports_dir / "districts.csv").write_text("Agency Name,State\nExample,OR\n", encoding="utf-8")
        (self.imports_dir / "elsi_export.zip").write_bytes(b"not-a-real-zip")

        response = self.client.get("/import?scan=1")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        body = response.get_data(as_text=True)
        self.assertIn("658416", body)
        self.assertIn("Open NCES ELSI", body)
        displayed = BeautifulSoup(body, "html.parser").select_one(".folder-callout code").text
        self.assertEqual(self.imports_dir.resolve(), Path(displayed))
        self.assertIn("Scan completed", body)
        self.assertIn("districts.csv", body)
        self.assertIn("Import this file", body)
        self.assertIn("elsi_export.zip", body)
        self.assertIn("still need extraction", body)

    def test_agreement_archive_filters_public_fields_without_exposing_paths_or_notes(self):
        with common.connect_db() as conn:
            conn.execute("""INSERT INTO districts (created_at,updated_at)
                            VALUES ('2026-01-01','2026-01-01')""")
            conn.execute("""INSERT INTO contract_discovery_runs (max_districts,status,started_at)
                            VALUES (1, 'completed', '2026-01-01')""")
            for status in ("unreviewed", "rejected"):
                conn.execute("""INSERT INTO district_contract_packages
                    (district_id,discovery_run_id,district_name,state,union_name,review_status,
                     current_as_of,notes,created_at,updated_at)
                    VALUES (1,1,'Pine Creek','OR','Association',?,'2026-01-01',
                            'Private annotations','2026-01-01','2026-01-01')""", (status,))
            conn.executemany("""INSERT INTO district_contract_documents
                (district_id,discovery_run_id,package_id,title,url,local_file_path,created_at)
                VALUES (1,1,?,?,?,'private-path.pdf','2026-01-01')""", [
                    (1, f"Salary schedule {n}", f"https://example.test/{n}") for n in range(26)
                ] + [(2, "Rejected candidate", "https://example.test/rejected")])
        for query in ("PINE", "association", "schedule"):
            response = self.client.get("/contracts", query_string={"q": query})
            self.assertEqual(response.status_code, 200)
            body = BeautifulSoup(response.data, "html.parser")
            self.assertNotIn("Private annotations", response.text)
            self.assertNotIn("private-path.pdf", response.text)
            self.assertNotIn("Rejected candidate", response.text)
            self.assertEqual(len(body.select("#archive tbody tr")), 25)
            self.assertTrue(body.select_one('#archive a[href$="/archive"]'))
            next_page = self.client.get(body.select_one("#archive nav a")["href"])
            self.assertEqual(len(BeautifulSoup(next_page.data, "html.parser").select("#archive tbody tr")), 1)
        self.assertIn("No agreement documents found", self.client.get("/contracts?q=unrelated").text)

    def test_search_route_reports_advanced_query_syntax_errors(self):
        page = BeautifulSoup(self.client.get("/search").data, "html.parser")
        token = page.select_one("button[formmethod=post]")["value"]
        response = self.client.post(
            "/search/run",
            data={"query_text": "budget AND", "search_method": "crawler", "csrf_token": token},
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertIn("Invalid search query", response.get_data(as_text=True))

    def test_advanced_result_highlighting_marks_positive_terms_and_escapes_html(self):
        rendered = str(
            self.app_module.highlight(
                "Counseling and budget <script>alert(1)</script>; not an old draft.",
                'counsel* AND "budget" NOT draft',
            )
        )

        self.assertIn("<mark>Counseling</mark>", rendered)
        self.assertIn("<mark>budget</mark>", rendered)
        self.assertNotIn("<mark>draft</mark>", rendered)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", rendered)
        self.assertNotIn("<script>", rendered)


if __name__ == "__main__":
    unittest.main()
