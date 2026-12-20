"""Linux opt-in TLS test adapted from CFOR's tests/test_nginx.py.

Run python -B tests/test_edscanner_nginx.py with OpenSSL and Nginx on
PATH, or set USERMGR_NGINX_BIN to the Nginx executable. No system changes.
"""

import os
import secrets
import socket
import socketserver
import ssl
import subprocess
import time
from contextlib import ExitStack, closing
from http.client import HTTPSConnection
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import SkipTest
from uuid import uuid4

LOCAL = "127.0.0.1"
DEPLOY = Path(__file__).resolve().parents[1] / "docs"


class Stub(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.server.calls.append((self.path, self.headers, body))
        if isinstance(self.server, HTTPServer):
            cookie = SimpleCookie(self.headers.get("Cookie", "")).get("__Secure-usermgr")
            status = {"active": 204, "offline": 503}.get(cookie.value, 403) if cookie else 401
            self.send_response(status)
            if status == 204:
                for key, value in self.server.verified.items():
                    self.send_header(key, value)
        else:
            self.send_response(200)
            # The gateway must discard arbitrary cookies and rebuild EdScanner's flags.
            cookie = {"/clear": "edscanner_session=;", "/other": "__Secure-usermgr=invalid;"}
            self.send_header("Set-Cookie", cookie.get(self.path, "edscanner_session=new.A-b_1; Path=/"))
        self.end_headers()

    do_POST = do_GET


def _serve(stack, server):
    stack.enter_context(server)
    server.calls = []
    Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    stack.callback(server.shutdown)
    return server


def _gateway(stack, root, port, manager, backend, key):
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-subj", f"/CN={LOCAL}", "-addext", f"subjectAltName=IP:{LOCAL}",
        "-out", "fullchain.pem", "-keyout", "privkey.pem",
    ], cwd=root, check=True, stderr=subprocess.PIPE)
    site = (DEPLOY / "edscanner.nginx.conf").read_text()
    site = site.replace("EDSCANNER_TLS_PORT", str(port)).replace("manager.example.invalid", LOCAL)
    site = site.replace("/etc/nginx/usermgr/", "").replace("/etc/nginx/edscanner/", "")
    site = site.replace(f"{LOCAL}:5190/", f"{LOCAL}:{manager.server_port}/")
    site = site.replace("/run/edscanner/app.sock", backend.server_address)
    (root / "site.conf").write_text(site)
    (root / "proxy-key.conf").write_text(f'proxy_set_header X-EdScanner-Proxy "{key}";')
    (root / "test.conf").write_text("""
        daemon off;
        master_process off;
        pid test.pid;
        error_log test.log crit;
        events {}
        http {
            access_log off;
            client_body_temp_path body;
            proxy_temp_path proxy;
            fastcgi_temp_path fastcgi;
            uwsgi_temp_path uwsgi;
            scgi_temp_path scgi;
            include site.conf;
        }
    """)
    nginx = os.getenv("USERMGR_NGINX_BIN", "nginx")
    cmd = [nginx, "-p", str(root), "-c", "test.conf", "-e", "stderr"]
    subprocess.run([*cmd, "-t"], check=True)
    process = stack.enter_context(subprocess.Popen(cmd))
    stack.callback(process.terminate)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(root / "fullchain.pem")
    for _ in range(100):
        if process.poll() is not None:
            raise RuntimeError("Nginx test listener exited early.")
        try:
            with socket.create_connection((LOCAL, port), timeout=1):
                return context
        except ConnectionRefusedError:
            time.sleep(0.03)
    raise TimeoutError("Nginx test listener did not start.")


def test_nginx():
    if __name__ != "__main__" and os.getenv("EDSCANNER_TEST_NGINX") != "1":
        raise SkipTest("Set EDSCANNER_TEST_NGINX=1 for the Linux proxy test.")
    if not __debug__:
        raise RuntimeError("Run this test without Python optimization.")
    with ExitStack() as stack:
        root = Path(stack.enter_context(TemporaryDirectory())).resolve()
        manager_lifetime = stack.enter_context(ExitStack())
        manager = _serve(manager_lifetime, HTTPServer((LOCAL, 0), Stub))
        manager.verified = {
            "X-UserMgr-Id": str(uuid4()), "X-UserMgr-App": "edscanner",
            "X-UserMgr-Role": "User", "X-UserMgr-Session": secrets.token_urlsafe(32),
        }
        backend = _serve(stack, socketserver.UnixStreamServer(str(root / "edscanner.sock"), Stub))
        key = secrets.token_urlsafe(32)
        with socket.socket() as sock:
            sock.bind((LOCAL, 0))
            port = sock.getsockname()[1]
        authority = f"{LOCAL}:{port}"
        origin = f"https://{authority}"
        context = _gateway(stack, root, port, manager, backend, key)

        def request(path, status, headers=None, body=None):
            with closing(HTTPSConnection(LOCAL, port, context=context, timeout=5)) as conn:
                conn.request("POST" if body else "GET", path, body, headers or {})
                response = conn.getresponse()
                response.read()
                assert response.status == status, (path, status, response.status)
                return response.headers

        fake = {
            **dict.fromkeys(manager.verified, "untrusted"), "X-UserMgr-Role": "Admin",
            "X-EdScanner-Proxy": "untrusted", "Authorization": "Bearer untrusted",
            "X-Forwarded-Prefix": "/wrong", "X-Forwarded-Proto": "http",
            "X-Original-URI": "/wrong", "Content-Type": "application/x-www-form-urlencoded",
        }
        request("/_edscanner_check", 404)
        request("/internal/check/edscanner", 404)
        assert request("/edscanner", 308)["Location"] == "/edscanner/"
        nav = request("/edscanner/", 302, {"Accept": "text/html"})
        assert nav["Location"] == f"https://{LOCAL}/usermgr/launch/edscanner"
        request("/edscanner/", 401, fake)
        request("/edscanner/", 401, {**fake, "Accept": "text/html", "Sec-Fetch-Mode": "cors"})
        request("/edscanner/", 403, {**fake, "Cookie": "__Secure-usermgr=denied"})
        request("/edscanner/", 500, {**fake, "Cookie": "__Secure-usermgr=offline"})
        auth = {**fake, "Cookie": "__Secure-usermgr=active; edscanner_session=.A-b_1; other=private"}
        request("/edscanner/", 403, auth, "csrf_token=form")
        request("/edscanner/", 403, {**auth, "Origin": "https://wrong.invalid"}, "csrf_token=form")
        assert not backend.calls
        result = request("/edscanner/run", 200, {**auth, "Origin": origin}, "csrf_token=form")
        target, check, empty = manager.calls[-1]
        assert target == "/internal/check/edscanner" and empty == b""
        assert check["X-Original-URI"] == "/edscanner/run" and check["Cookie"] == auth["Cookie"]
        assert "Authorization" not in check and "X-UserMgr-Id" not in check
        path, forwarded, body = backend.calls.pop()
        assert path == "/run" and body == b"csrf_token=form"
        expected = {
            **manager.verified, "X-EdScanner-Proxy": key, "X-Forwarded-Prefix": "/edscanner",
            "X-Forwarded-Proto": "https", "Host": authority, "Origin": origin,
            "Cookie": "edscanner_session=.A-b_1", "Content-Type": fake["Content-Type"],
        }
        for name, value in expected.items():
            assert forwarded.get_all(name) == [value], name
        assert "Authorization" not in forwarded and "X-Original-URI" not in forwarded
        flags = "Path=/edscanner/; Secure; HttpOnly; SameSite=Lax"
        assert result.get_all("Set-Cookie") == [f"edscanner_session=new.A-b_1; {flags}"]
        assert "no-store" in result["Cache-Control"]
        request("/edscanner/", 200, auth)
        assert manager.calls[-1][1]["X-Original-URI"] == "/edscanner/"
        clear = request("/edscanner/clear", 200, auth)
        assert clear.get_all("Set-Cookie") == [f"edscanner_session=; Max-Age=0; {flags}"]
        other = request("/edscanner/other", 200, {"Cookie": "__Secure-usermgr=active"})
        assert "Set-Cookie" not in other and "Cookie" not in backend.calls[-1][1]
        manager_lifetime.close()
        backend.calls.clear()
        request("/edscanner/run", 500, {**auth, "Origin": origin}, "csrf_token=form")
        assert not backend.calls


if __name__ == "__main__":
    test_nginx()
    print("EdScanner HTTPS proxy checks passed.")
