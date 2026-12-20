"""Ingress and form controls, with no app database, workers or external services."""
import os
import secrets
import socket
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import uuid4

from flask import Flask, Response, abort, render_template_string, request

import ed_auth
import usermgr_client as client
from tests.auth_support import HOST, MANAGER, protected_env, request_options


def sample_app(provision):
    app = Flask(__name__)
    app.testing = True

    @app.route("/", methods=["GET", "POST"])
    def home():
        return render_template_string("{{ csrf_token() }} {{ is_admin }} {{ account_url }} "
                                      "{{ logout_url }} {{ url_for('admin') }}")

    @app.get("/admin")
    def admin():
        return "private"

    @app.get("/download")
    def download():
        return Response(iter((b"a" * 1048576, b"more")))

    def authorize(actor):
        if request.endpoint == "admin" and actor and actor.role != "Admin":
            abort(403)

    ed_auth.install_auth(app, authorize, provision)
    return app


class EdAuthTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.config = protected_env(Path(root))
        self.enterContext(patch.dict(os.environ, self.config))
        os.environ.pop("SSLKEYLOGFILE", None)
        self.enterContext(patch.object(ed_auth, "_gateway", None))
        self.enterContext(patch.object(socket, "AF_UNIX", 1, create=True))
        self.actor = client.SessionIdentity(str(uuid4()), "User", "edscanner", secrets.token_urlsafe(32))
        self.grants = {self.actor}
        self.check = self.enterContext(patch.object(client.Revalidator, "is_active",
                                                    side_effect=self.grants.__contains__))
        self.provision = Mock()
        self.app = sample_app(self.provision)
        self.browser = self.app.test_client()

    def test_configuration_is_required_and_keys_are_distinct(self):
        for name, value in (
            ("EDSCANNER_ACCESS_MODE", ""), ("EDSCANNER_ACCESS_MODE", "UserMgr"),
            ("USERMGR_ORIGIN", "http://manager.example.test"),
            ("EDSCANNER_ORIGIN", "https://other.example.test"),
            ("EDSCANNER_ORIGIN", MANAGER + ":70000"),
            ("EDSCANNER_ORIGIN", MANAGER + "/edscanner/"),
            ("EDSCANNER_RECHECK_KEY_FILE", "relative"),
            ("EDSCANNER_RECHECK_KEY_FILE", self.config["EDSCANNER_PROXY_KEY_FILE"]),
        ):
            with self.subTest(name=name), patch.dict(os.environ, {name: value}):
                with self.assertRaises(ed_auth.ConfigurationError):
                    sample_app(Mock())
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ed_auth.ConfigurationError):
                sample_app(Mock())
        with patch.dict(sys.modules, {"usermgr_client": None}):
            with self.assertRaises(ed_auth.ConfigurationError):
                sample_app(Mock())

    def test_standalone_loopback_csrf_and_no_client(self):
        with patch.dict(sys.modules, {"usermgr_client": None}):
            os.environ["EDSCANNER_ACCESS_MODE"] = "standalone"
            browser = sample_app(self.provision).test_client()
            nonce = browser.get("/").text.split()[0]
            self.provision.assert_called_once_with(None)
            self.assertEqual(browser.get("/admin").status_code, 200)
            for headers in ({"Host": "other.example.test"}, {"X-Forwarded-Proto": "https"},
                            {"X-UserMgr-Role": "Admin"}, {"Forwarded": "bad"}):
                self.assertEqual(browser.get("/", headers=headers).status_code, 403)
            self.assertEqual(browser.get("/", environ_overrides={"REMOTE_ADDR": "192.0.2.1"}).status_code, 403)
            self.assertEqual(browser.post("/", data={"csrf_token": nonce}).status_code, 200)
            self.assertEqual(browser.post("/", data={"x": "1"}).status_code, 403)
            self.assertEqual(browser.post("/", data={"csrf_token": nonce},
                                          headers={"Origin": "http://wrong.example.test"}).status_code, 403)
            self.check.assert_not_called()

    def test_reject_direct_misrouted_and_forged_requests_before_provisioning(self):
        for path in ("/", "/unknown", "/static/icons.svg"):
            self.assertEqual(self.browser.get(path).status_code, 403)
        options = request_options(self.actor)
        options.pop("environ_overrides")
        self.assertEqual(self.browser.get("/", **options).status_code, 403)
        headers = request_options(self.actor)["headers"]
        for name in set(headers) - {"Origin"}:
            with self.subTest(missing=name):
                options = request_options(self.actor)
                del options["headers"][name]
                self.assertEqual(self.browser.get("/", **options).status_code, 403)
        for name, value in (("Authorization", "Bearer untrusted"), ("Host", "evil.invalid"),
                            ("Forwarded", "untrusted"), ("X-Forwarded-Host", HOST),
                            ("X-UserMgr-Id", "username"), ("X-UserMgr-App", "another"),
                            ("X-UserMgr-Role", "Admin"), ("X-EdScanner-Proxy", "untrusted"),
                            ("X-UserMgr-Session", "invalid"), ("X-Forwarded-Prefix", "/")):
            with self.subTest(forged=name):
                options = request_options(self.actor)
                options["headers"][name] = value
                self.assertEqual(self.browser.get("/", **options).status_code, 403)
        options = request_options(self.actor)
        self.browser.set_cookie("__Secure-usermgr", "untrusted", domain=HOST, path="/edscanner/")
        self.assertEqual(self.browser.get("/", **options).status_code, 403)
        self.browser.delete_cookie("__Secure-usermgr", domain=HOST, path="/edscanner/")
        self.assertEqual(self.browser.get("/admin", **options).status_code, 403)
        self.assertEqual(self.browser.options("/", **options).status_code, 403)
        self.assertEqual(self.browser.put("/", **options).status_code, 405)
        self.provision.assert_not_called()

    def test_ui_binding_and_cross_origin_writes(self):
        options = request_options(self.actor)
        page = self.browser.get("/", **options)
        self.assertEqual(page.status_code, 200)
        self.assertIn(f"False {MANAGER}/usermgr/account {MANAGER}/usermgr/signout /edscanner/admin", page.text)
        self.assertIn("no-store", page.headers["Cache-Control"])
        self.assertEqual(page.headers["X-Frame-Options"], "DENY")
        cookie = self.browser.get_cookie("edscanner_session", domain=HOST, path="/edscanner/")
        self.assertTrue(cookie.secure and cookie.http_only and cookie.origin_only and cookie.same_site == "Lax")
        data = self.app.session_interface.get_signing_serializer(self.app).loads(cookie.value)
        self.assertEqual(set(data), {"csrf", "owner"})
        nonce = data["csrf"]
        self.assertEqual(nonce, page.text.split()[0])
        form = {"csrf_token": nonce}
        self.assertEqual(self.browser.post("/", data=form, **options).status_code, 200)
        self.assertEqual(self.browser.post("/", json=form, **options).status_code, 415)
        self.assertEqual(self.browser.get("/?csrf_token=bad", **options).status_code, 400)
        for value in ("", "bad", [nonce, nonce]):
            self.assertEqual(self.browser.post("/", data={"csrf_token": value}, **options).status_code, 403)
        options["headers"]["X-CSRF-Token"] = nonce
        self.assertEqual(self.browser.post("/", data=form, **options).status_code, 403)
        self.assertEqual(self.browser.post("/", data={"ok": "1"}, **options).status_code, 200)
        del options["headers"]["X-CSRF-Token"]
        del options["headers"]["Origin"]
        self.assertEqual(self.browser.post("/", data=form, **options).status_code, 403)
        options["headers"]["Origin"] = MANAGER
        self.assertEqual(self.browser.post("/", data=form, **options).status_code, 403)

    def test_stale_form_on_login_role_or_owner_change(self):
        for actor in (replace(self.actor, user_id=str(uuid4())), replace(self.actor, role="Admin"),
                      replace(self.actor, session_id=secrets.token_urlsafe(32))):
            self.grants.add(actor)
            nonce = self.browser.get("/", **request_options(self.actor)).text.split()[0]
            self.provision.reset_mock()
            stale = self.browser.post("/", data={"csrf_token": nonce}, **request_options(actor))
            self.assertEqual(stale.status_code, 403)
            self.provision.assert_not_called()
            self.assertNotEqual(nonce, self.browser.get("/", **request_options(actor)).text.split()[0])
            if actor.role == "Admin":
                self.assertEqual(self.browser.get("/admin", **request_options(actor)).status_code, 200)

    def test_fail_closed_during_request_worker_or_download(self):
        options = request_options(self.actor)
        actor = self.actor
        stored = ed_auth.identity_from_job(actor.user_id, actor.role, actor.session_id)
        self.assertEqual(stored, actor)
        self.assertTrue(ed_auth.is_active(stored))
        self.assertFalse(ed_auth.is_active(ed_auth.identity_from_job("", "Admin", "broken")))
        with patch.object(ed_auth, "_gateway", None):
            self.assertTrue(ed_auth.protected_mode())
            self.assertFalse(ed_auth.is_active(stored))
            self.assertFalse(ed_auth.is_active(None))
        with self.browser.get("/download", **options) as response:
            chunks = iter(response.response)
            self.assertEqual(len(next(chunks)), 1048576)
            self.grants.clear()
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                next(chunks)
        self.assertFalse(ed_auth.is_active(stored))
        self.check.side_effect = [True, False]
        self.assertEqual(self.browser.get("/", **options).status_code, 403)
        self.check.side_effect = TimeoutError
        self.assertEqual(self.browser.get("/", **options).status_code, 403)
        self.assertFalse(ed_auth.is_active(stored))
