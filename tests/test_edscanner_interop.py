"""Optional integration, requiring the UserMgr source and both projects'
dependencies on PYTHONPATH. SQLCipher, activation, grants, registration,
research history, provisioning store and client checks are real. Test clients
replace socket and HTTPS transports. Background processing stays disabled.
"""
import os
import re
import secrets
import socket
import subprocess
import sys
import unittest
from importlib.util import find_spec
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import ed_auth
import usermgr_client
from tests.auth_support import APP_ORIGIN, HOST, MANAGER, protected_env, request_options


@unittest.skipUnless(find_spec("usermgr"), "Requires the separate UserMgr server environment")
class UserMgrInterop(unittest.TestCase):
    def test_registration_scoped_login_grant_rotation_and_logout(self):
        if __name__ != "__main__":
            # Isolate app.py's module-global database and worker configuration
            # from other tests, whatever order discovery chooses.
            subprocess.run([sys.executable, "-B", "-m", "tests.test_edscanner_interop"],
                           cwd=Path(__file__).resolve().parents[1], check=True, timeout=90)
            return

        import pyotp
        import usermgr
        from usermgr import auth, recheck
        from usermgr.store import Store, digest, keygen

        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, protected_env(root)))
        self.enterContext(patch.object(socket, "AF_UNIX", 1, create=True))
        self.enterContext(patch.object(ed_auth, "_gateway", None))
        os.environ.pop("SSLKEYLOGFILE", None)
        os.environ["USERMGR_APP_PORTS"] = '{"/edscanner/":9441}'
        master = root / "keys" / "master"
        keygen(master)
        store = Store(root / "data" / "users.db", master)
        _, invitation = store.initialize("operator")
        key = root / "private" / "recheck"
        os.environ["USERMGR_RECHECK_HASHES"] = recheck.issue_key("edscanner", key)
        os.environ["EDSCANNER_RECHECK_KEY_FILE"] = str(key)
        manager = usermgr.create_app(store, MANAGER)
        manager.config.update(TESTING=True, SERVER_NAME=HOST, PREFERRED_URL_SCHEME="https")
        operator, reader, second = (manager.test_client() for _ in range(3))
        test = self

        class Transport:
            offline = False

            def __init__(self, host, port, *, timeout, context):
                test.assertEqual((host, port), (HOST, 443))
                test.assertTrue(timeout and context.check_hostname)

            def request(self, method, path, body, headers):
                if self.offline:
                    raise TimeoutError
                test.assertEqual(method, "POST")
                test.assertIn(path, ("/usermgr/api/register", "/usermgr/api/revalidate"))
                res = manager.test_client(use_cookies=False).post(path, headers=headers, data=body)
                self.response = SimpleNamespace(status=res.status_code, read=BytesIO(res.data).read,
                                                getheader=res.headers.get)

            def getresponse(self):
                return self.response

            def close(self):
                pass

        self.enterContext(patch.object(usermgr_client, "HTTPSConnection", Transport))
        base = root / "research" / "edscanner.db"
        history = root / "ledger" / "history.db"
        base.parent.mkdir(mode=0o700)
        history.parent.mkdir(mode=0o700)
        os.environ.update(EDSCANNER_DB_PATH=str(base), EDSCANNER_STATE_DIR=str(base.parent),
                          EDSCANNER_PROVISION_SOCKET=str(Path(root.anchor) / "mock-edscanner.sock"))
        from workspace import migrate, provision, provision_store
        import common

        self.enterContext(patch.object(common, "configure_logging"))
        migrate.prepare(base, history, new=True)
        checker = ed_auth.build_checker()

        def provision_call(_path, actor):
            provision_store.provision_once(base, history, actor.user_id, lambda: checker.is_active(actor))

        self.enterContext(patch.object(provision, "request_workspace", provision_call))
        import app
        import job_access as jobs

        app.app.testing = True
        browser = app.app.test_client()

        def search_token(identity):
            page = browser.get("/search", **request_options(identity))
            self.assertEqual(page.status_code, 200)
            self.assertIn(MANAGER + "/usermgr/account", page.text)
            self.assertIn(MANAGER + "/usermgr/signout", page.text)
            return re.search(r'name="csrf_token" value="([^"]+)"', page.text)[1]

        def submit(client, route, **data):
            session = client.get_cookie(usermgr.SCOPED_COOKIE, domain=HOST, path="/usermgr/")
            return client.post("/usermgr/" + route, headers={"Origin": MANAGER},
                               data={"csrf": digest("form/" + session.value), **data})

        def secret(response):
            self.assertEqual(response.status_code, 200)
            return re.search(r'<code class="secret">([^<]+)', response.text)[1]

        def enroll(client, username, code):
            self.assertEqual(client.get("/usermgr/activate").status_code, 200)
            self.assertEqual(submit(client, "activate", username=username, code=code).status_code, 303)
            page = client.get("/usermgr/setup?two_step=1")
            otp = pyotp.TOTP(re.search(r'id="factor">([^<]+)', page.text)[1])
            password = secrets.token_urlsafe(24)
            response = submit(client, "setup?two_step=1", password=password, repeat=password, otp=otp.now())
            self.assertEqual(response.status_code, 303)
            return password, otp

        def check(client):
            cookie = client.get_cookie(usermgr.SCOPED_COOKIE, domain=HOST, path="/edscanner/")
            proxy = manager.test_client(use_cookies=False)
            return proxy.get("/internal/check/edscanner", headers={
                "Cookie": f"{usermgr.SCOPED_COOKIE}={cookie.value if cookie else ''}",
                "X-Original-URI": "/edscanner/",
            })

        def actor(client):
            res = check(client)
            self.assertEqual(res.status_code, 204)
            return usermgr_client.trusted_session(res.headers, "edscanner")

        enroll(operator, "operator", invitation)
        token = secret(submit(operator, "apps", method="token", app_id="edscanner", path="/edscanner/"))
        registration = (MANAGER, "edscanner", "EdScanner", "/edscanner/", token)
        self.assertEqual(usermgr_client.register_app(*registration),
                         dict(status="pending", app_id="edscanner", name="EdScanner", path="/edscanner/"))
        with self.assertRaises(usermgr_client.RegistrationError):
            usermgr_client.register_app(*registration)
        self.assertEqual(check(reader).status_code, 403)
        self.assertEqual(submit(operator, "apps/edscanner", action="approve").status_code, 303)
        self.assertEqual(operator.get("/usermgr/launch/edscanner").status_code, 403)
        self.assertEqual(check(reader).status_code, 401)
        code = secret(submit(operator, "users/new", username="reader", grant="edscanner"))
        password, otp = enroll(reader, "reader", code)
        self.assertEqual(reader.get("/usermgr/launch/edscanner").location, APP_ORIGIN + "/edscanner/")
        first = actor(reader)
        self.assertEqual(first.role, "User")
        self.assertEqual(second.get("/usermgr/login").status_code, 200)
        login = submit(second, "login", username="reader", password=password)
        self.assertEqual(login.location, "/usermgr/login/code")
        at = auth.now() + 30
        with patch.object(auth, "now", return_value=at):
            self.assertEqual(submit(second, "login/code", otp=otp.at(at)).status_code, 303)
        current = actor(second)
        self.assertEqual(first.user_id, current.user_id)
        self.assertNotEqual(first.session_id, current.session_id)
        nonce = search_token(first)
        stale = browser.post("/search/run", **request_options(current), data={"csrf_token": nonce})
        self.assertEqual(stale.status_code, 403)
        self.assertEqual(submit(reader, "logout").status_code, 303)
        self.assertEqual(check(reader).status_code, 401)
        self.assertEqual(browser.get("/", **request_options(first)).status_code, 403)
        self.assertTrue(ed_auth.is_active(current))
        self.assertEqual(browser.get("/settings", **request_options(current)).status_code, 403)
        form = {"csrf_token": search_token(current), "query_text": "private evidence", "search_method": "crawler"}
        response = browser.post("/search/run", **request_options(current), data=form)
        self.assertEqual(response.location, "/edscanner/runs/1")
        self.assertTrue(jobs.check(jobs.SEARCH, 1))
        response = browser.post("/runs/1/history", **request_options(current),
                                data={"csrf_token": form["csrf_token"], "action": "save"})
        self.assertEqual(response.status_code, 302)
        self.assertIn("private evidence", browser.get("/history?view=saved", **request_options(current)).text)
        alternate = manager.test_client()
        code = secret(submit(operator, "users/new", username="other", grant="edscanner"))
        enroll(alternate, "other", code)
        outsider = actor(alternate)
        self.assertNotIn("private evidence", browser.get("/history", **request_options(outsider)).text)
        self.assertEqual(browser.get("/runs/1/export.csv", **request_options(outsider)).status_code, 404)
        user = "users/" + current.user_id
        change = submit(operator, user, version=2, action="save", grant="edscanner", role_edscanner="Admin")
        self.assertEqual(change.status_code, 303)
        admin = actor(second)
        self.assertFalse(ed_auth.is_active(current))
        self.assertFalse(jobs.check(jobs.SEARCH, 1))
        self.assertEqual(browser.get("/settings", **request_options(admin)).status_code, 200)
        Transport.offline = True
        self.assertEqual(browser.get("/settings", **request_options(admin)).status_code, 403)
        Transport.offline = False
        self.assertEqual(submit(operator, user, version=3, action="save").status_code, 303)
        self.assertEqual(check(second).status_code, 403)
        self.assertFalse(ed_auth.is_active(admin))
        self.assertEqual(submit(operator, user, version=4, action="save", grant="edscanner").status_code, 303)
        restored = actor(second)
        self.assertNotEqual(restored.session_id, current.session_id)
        self.assertEqual(restored.user_id, current.user_id)
        self.assertFalse(ed_auth.is_active(current))
        self.assertTrue(ed_auth.is_active(restored))
        self.assertIn("private evidence", browser.get("/history?view=saved", **request_options(restored)).text)
        self.assertEqual(browser.get("/runs/1/export.csv", **request_options(restored)).status_code, 200)
        provision_store.verify(base, history)
        with patch.object(recheck, "now", return_value=auth.now() + usermgr.IDLE + 60):
            self.assertFalse(ed_auth.is_active(restored))
        self.assertEqual(submit(operator, user, version=5, action="disable").status_code, 303)
        self.assertFalse(ed_auth.is_active(restored))


if __name__ == "__main__":
    unittest.main()
