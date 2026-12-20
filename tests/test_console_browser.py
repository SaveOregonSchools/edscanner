"""Opt-in rendering check. No HTTP listener, district requests or paid services."""
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import urlsplit


@unittest.skipUnless(os.environ.get("EDSCANNER_BROWSER_TESTS") == "1", "Requires Playwright Chromium")
class ConsoleBrowserTest(unittest.TestCase):
    def test_research_console(self):
        # Isolate app imports, the database, local settings and logging from every other test.
        with TemporaryDirectory() as state:
            env = {
                **os.environ,
                "EDSCANNER_STATE_DIR": state,
                "EDSCANNER_DB_PATH": str(Path(state) / "data" / "disposable.db"),
                "EDSCANNER_ACCESS_MODE": "standalone",
                "EDSCANNER_DISABLE_WORKER": "1",
            }
            subprocess.run(
                [sys.executable, "-B", "-c", "from tests.test_console_browser import _exercise; _exercise()"],
                cwd=Path(__file__).resolve().parents[1],
                env=env, check=True, timeout=120,
            )


def _exercise():
    from playwright.sync_api import sync_playwright

    import app
    import common

    app.app.testing = True
    client = app.app.test_client()
    with common.connect_db() as db:
        db.execute("""INSERT INTO search_runs (query_text, status, started_at)
                      VALUES ('budget AND audit', 'completed', '2026-01-02')""")

    errors = []

    def intercept(route):
        url = urlsplit(route.request.url)
        if url.netloc != "localhost" or route.request.method != "GET":
            errors.append("Unexpected request outside local GET routes")
            return route.abort()
        with client.get(url.path, query_string=url.query) as response:
            if response.status_code != 200:
                errors.append((url.path, response.status_code))
            route.fulfill(
                body=response.data, status=response.status_code, content_type=response.content_type,
                headers={"Content-Security-Policy": response.headers["Content-Security-Policy"]},
            )

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page()
            page.route("**/*", intercept)
            page.set_default_timeout(6000)
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto("http://localhost/")
            assert "campus.svg" in page.locator(".panorama").evaluate("el => getComputedStyle(el).backgroundImage")
            assert page.locator(".module-button:visible").count() == 15
            page.locator('[data-filter="monitoring"]').click()
            assert page.locator(".module-button:visible").count() == 3
            page.keyboard.press("/")
            page.keyboard.type("does-not-match")
            page.locator("#reset-directory").click()
            page.locator('[data-view="list"]').click()
            page.reload()
            assert page.locator(".list-view").count() == 1
            page.locator('[data-view="grid"]').click()
            for path in ("", "search", "history", "districts", "school-boards", "contracts",
                         "help", "guided-search/", "import", "settings"):
                page.goto("http://localhost/" + path)
                for width in (1440, 1050, 390, 320):
                    page.set_viewport_size({"width": width, "height": 820})
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (path, width)
                    if path == "history":
                        table = page.locator(".table-scroll")
                        assert table.evaluate("el => el.scrollWidth <= el.clientWidth"), width
                    if path == "" and width == 390:
                        page.locator(".category-picker").select_option("boards")
                        assert page.locator(".module-button:visible").count() == 3
                        page.locator(".category-picker").select_option("all")
            page.goto("http://localhost/")
            page.keyboard.press("/")
            page.keyboard.type("salary schedules")
            page.keyboard.press("Enter")
            page.wait_for_url("http://localhost/contracts")
            assert not errors, errors
        finally:
            browser.close()
