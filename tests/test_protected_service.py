"""Exercise Gunicorn's actual WSGI socket and all in-process workers on Linux."""
import http.client
import os
from importlib.util import find_spec
from pathlib import Path
import secrets
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from tests.auth_support import APP_ORIGIN, protected_env, request_options
from usermgr_client import SessionIdentity


@unittest.skipUnless(sys.platform.startswith("linux") and find_spec("gunicorn"), "Requires Linux Gunicorn")
class ServiceTest(unittest.TestCase):
    def test_private_listener_and_worker_startup(self):
        from workspace import migrate, provision_store
        import common

        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            base, history = root / "data" / "ed.db", root / "records" / "history.db"
            base.parent.mkdir(mode=0o700)
            history.parent.mkdir(mode=0o700)
            with patch.object(common, "ensure_directories"):
                migrate.prepare(base, history, new=True)
            user = SessionIdentity(str(uuid4()), "User", "edscanner", secrets.token_urlsafe(32))
            provision_store.provision_once(base, history, user.user_id, lambda: True)
            path = str(root / "private.sock")
            # No credentials or networking. Only replace the manager's decision.
            (root / "fixture_wsgi.py").write_text("""
import os
from usermgr_client import Revalidator
Revalidator.is_active = lambda self, actor: actor.session_id == os.environ["FIXTURE_SESSION"]
import app
assert app._workers_enabled and app._worker_lock
application = app.app
""")
            env = {**os.environ, **protected_env(root), "EDSCANNER_STATE_DIR": str(root),
                   "EDSCANNER_DB_PATH": str(base), "EDSCANNER_PROVISION_SOCKET": str(root / "provision.sock"),
                   "EDSCANNER_DISABLE_WORKER": "0", "SSLKEYLOGFILE": "", "FIXTURE_SESSION": user.session_id,
                   "PYTHONDONTWRITEBYTECODE": "1"}
            cmd = [sys.executable, "-B", "-m", "gunicorn", "--bind", "unix:" + path, "--workers", "1",
                   "--threads", "4", "--no-control-socket", "--umask", "7", "--pythonpath", str(root),
                   "fixture_wsgi:application"]

            def get(headers):
                conn = http.client.HTTPConnection("localhost")
                conn.sock = socket.socket(socket.AF_UNIX)
                conn.sock.settimeout(15)
                try:
                    conn.sock.connect(path)
                    conn.request("GET", "/", headers=headers)
                    response = conn.getresponse()
                    return response.status, response.read(), response.getheader("Set-Cookie")
                finally:
                    conn.close()

            with subprocess.Popen(cmd, env=env, cwd=Path(__file__).resolve().parents[1]) as server:
                try:
                    for _ in range(200):
                        if Path(path).exists() or server.poll() is not None:
                            break
                        time.sleep(0.05)
                    self.assertIsNone(server.poll())
                    self.assertEqual(Path(path).stat().st_mode & 0o007, 0)
                    headers = {**request_options(user)["headers"], "Host": APP_ORIGIN.removeprefix("https://")}
                    self.assertEqual(get({**headers, "X-EdScanner-Proxy": "forged"})[0], 403)
                    status, html, cookie = get(headers)
                    self.assertEqual(status, 200)
                    self.assertIn(b"/edscanner/history", html)
                    self.assertIn("Secure", cookie)
                    self.assertIn("Path=/edscanner/", cookie)
                finally:
                    server.terminate()
                    server.wait(timeout=20)
