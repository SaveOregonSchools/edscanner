"""No DNS, sockets or live district requests."""
from io import BytesIO
import socket
import unittest
from unittest.mock import Mock, patch

import requests
import urllib3

import limited_crawl as crawl


def answers(*addresses):
    return [(socket.AF_INET6 if ":" in ip else socket.AF_INET,
             socket.SOCK_STREAM, 6, "", (ip, 443)) for ip in addresses]


def reply(body=b"hello", status=200, **headers):
    return urllib3.HTTPResponse(
        body=BytesIO(body), status=status, headers=headers, preload_content=False
    )


class ResearchSessionTests(unittest.TestCase):
    def setUp(self):
        self.dns = self.enter_patch("limited_crawl.socket.getaddrinfo")
        self.dns.return_value = answers("8.8.8.8")
        self.transport = self.enter_patch("urllib3.HTTPConnectionPool.urlopen", autospec=True)
        self.cancel = Mock(return_value=False)
        self.session = crawl.ResearchSession(self.cancel)
        self.addCleanup(self.session.close)

    def enter_patch(self, name, **options):
        context = patch(name, **options)
        self.addCleanup(context.stop)
        return context.start()

    def test_numeric_pin_with_original_hostname_no_ambient_auth_or_proxy(self):
        self.dns.side_effect = [answers("8.8.8.8"), answers("10.1.1.1")]
        self.transport.return_value = reply(b"User-agent: *", **{"Content-Type": "text/plain"})
        self.session.cookies["session"] = "private"
        self.session.headers["X-Api-Key"] = "secret"
        self.assertFalse(self.session.trust_env)
        with self.session.get(
            "https://district.example/robots.txt?lang=en", stream=True, timeout=300,
            auth=("alice", "example"), proxies={"https": "https://proxy.example"},
            headers={"Host": "wrong", "X-UserMgr-UUID": "private"}, verify=False
        ) as result:
            self.assertEqual(b"".join(result.iter_content(4)), b"User-agent: *")
        self.dns.assert_called_once()
        call = self.transport.call_args
        pool, method, path = call.args
        self.assertEqual((pool.host, pool.port), ("8.8.8.8", 443))
        self.assertEqual(pool.assert_hostname, "district.example")
        self.assertEqual(pool.conn_kw["server_hostname"], "district.example")
        self.assertEqual(pool.cert_reqs, "CERT_REQUIRED")
        self.assertEqual((method, path), ("GET", "/robots.txt?lang=en"))
        self.assertEqual(call.kwargs["timeout"], 5)
        self.assertFalse(call.kwargs["redirect"])
        self.assertFalse(call.kwargs["retries"])
        headers = call.kwargs["headers"]
        self.assertEqual(headers["Host"], "district.example")
        self.assertEqual(headers["Accept-Encoding"], "identity")
        self.assertEqual(set(headers), {"Host", "Accept", "Accept-Encoding", "User-Agent", "Connection"})

    def test_private_literals_and_credentialed_or_nonstandard_requests_never_connect(self):
        for url in (
            "http://localhost", "http://127.0.0.1", "http://10.12.1.1", "http://169.254.169.254/",
            "https://100.64.0.1", "http://[::1]", "http://[::ffff:127.0.0.1]",
            "https://[fc00::1]", "http://[64:ff9b::7f00:1]", "https://224.0.0.1",
            "http://[2002:7f00:1::]", "http://[ff0e::1]", "https://school.example:8443/",
            "https://test:pw@district.example/", "file:///tmp/report",
        ):
            with self.subTest(url=url), self.assertRaises(requests.RequestException):
                self.session.get(url)
        with self.assertRaises(requests.RequestException):
            self.session.post("https://district.example")
        self.transport.assert_not_called()

    def test_dns_resolution_fails_closed(self):
        for value in ([], answers("8.8.8.8", "::1"), answers("192.168.0.1"),
                      answers("10.1.2.3", "8.8.8.8"), socket.gaierror()):
            self.dns.side_effect = [value]
            with self.subTest(value=value), self.assertRaises(requests.RequestException):
                self.session.get("https://school.example")
        self.transport.assert_not_called()

    def test_redirect_closed_unread_and_same_host_rechecked(self):
        self.dns.side_effect = [answers("8.8.8.8"), answers("172.16.0.5")]
        raw = reply(status=302, Location="/new")
        self.transport.return_value = raw
        with self.assertRaises(requests.RequestException):
            self.session.get("https://district.example/")
        self.assertEqual(raw.tell(), 0)
        self.assertTrue(raw.closed)
        self.transport.assert_called_once()
        self.assertEqual(self.dns.call_count, 2)

    def test_cross_host_redirect_and_http_upgrade(self):
        self.dns.side_effect = [answers("8.8.8.8"), answers("2606:4700:4700::1111")]
        self.transport.side_effect = [
            reply(status=301, Location="https://public.example/board"),
            reply(b"Meeting"),
        ]
        response = self.session.get("http://district.example")
        self.assertEqual((response.url, response.text), ("https://public.example/board", "Meeting"))
        self.assertEqual(len(response.history), 1)
        self.assertEqual(self.transport.call_args_list[0].args[0].port, 80)
        self.assertEqual(self.transport.call_args.args[0].host, "2606:4700:4700::1111")
        self.assertEqual(self.transport.call_args.kwargs["headers"]["Host"], "public.example")

    def test_private_redirect_and_cancellation(self):
        self.transport.return_value = reply(status=307, Location="//127.0.0.1/private")
        with self.assertRaises(requests.RequestException):
            self.session.get("https://district.example")
        self.cancel.return_value = True
        with self.assertRaises(requests.RequestException):
            self.session.get("https://another.example")
        self.transport.assert_called_once()

    def test_redirect_and_total_request_budgets(self):
        self.transport.side_effect = lambda *a, **kw: reply(status=302, Location="/again")
        with self.assertRaises(requests.TooManyRedirects):
            self.session.get("https://district.example")
        self.assertEqual(self.transport.call_count, crawl.MAX_REDIRECTS + 1)
        for _ in range(crawl.MAX_REQUESTS - self.transport.call_count):
            self.session.get("https://district.example", allow_redirects=False)
        with self.assertRaises(requests.Timeout):
            self.session.get("https://district.example")
        self.assertEqual(self.transport.call_count, crawl.MAX_REQUESTS)

    def test_denies_encoded_content_and_caps_streams(self):
        self.transport.side_effect = [reply(**{"Content-Encoding": "gzip"}), reply(b"abcde")]
        with self.assertRaises(requests.RequestException):
            self.session.get("https://district.example", stream=True)
        with patch.object(crawl, "MAX_BYTES", 4), self.assertRaises(requests.RequestException):
            self.session.get("https://district.example")

    def test_large_or_pdf_bodies_closed_without_reading(self):
        for headers in ({"Content-Length": str(crawl.MAX_BYTES + 1)}, {"Content-Type": "application/pdf"}):
            raw = reply(**headers)
            self.transport.return_value = raw
            with self.assertRaises(requests.RequestException):
                self.session.get("https://district.example/page", stream=True)
            self.assertTrue(raw.closed)
            self.assertEqual(raw.tell(), 0)

    def test_robots_keeps_smaller_budget_across_redirects(self):
        self.transport.side_effect = [reply(status=302, Location="/policy"), reply(b"12345")]
        with patch.object(crawl, "MAX_ROBOTS_BYTES", 4), self.assertRaises(requests.RequestException):
            self.session.get("https://district.example/robots.txt")

    def test_district_search_obeys_robots_and_skips_sitemaps_and_pdf(self):
        from search_engine import SearchSettings, search_district

        self.transport.side_effect = [
            reply(b"User-agent: *\nDisallow: /private\nSitemap: https://school.example/map.xml\n"),
            reply(b'<a href="/private">staff</a><a href="/board">news</a><a href="/report">file</a>',
                  **{"Content-Type": "text/html"}),
            reply(b"<h1>Budget</h1><p>Budget vote</p>", **{"Content-Type": "text/html"}),
            reply(b"dummy", **{"Content-Type": "application/pdf"}),
        ]
        settings = SearchSettings(limited=True, max_pages_per_district=5, delay_seconds=0,
                                  respect_robots=True, search_method="crawler")
        with patch("search_engine.parse_pdf") as parse_pdf:
            matches = search_district({"website_normalized": "https://school.example"}, "budget", settings)
        self.assertEqual([item["url"] for item in matches], ["https://school.example/board"])
        self.assertEqual([call.args[2] for call in self.transport.call_args_list],
                         ["/robots.txt", "/", "/board", "/report"])
        parse_pdf.assert_not_called()

    def test_deadline_includes_streamed_content_and_followup_calls(self):
        self.transport.return_value = reply()
        response = self.session.get("https://district.example", stream=True)
        with patch.object(crawl, "monotonic", return_value=crawl.monotonic() + crawl.MAX_SECONDS + 1):
            with self.assertRaises(requests.Timeout):
                _ = response.content
            with self.assertRaises(requests.Timeout):
                self.session.get("https://district.example")
        self.transport.assert_called_once()


class SimulatedSocketTests(unittest.TestCase):
    def test_urllib3_connects_to_checked_address_and_streams_after_pool_close(self):
        sock = Mock()
        sock.makefile.return_value = BytesIO(
            b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nConnection: close\r\n\r\nhello"
        )
        with (
            patch("limited_crawl.socket.getaddrinfo", return_value=answers("8.8.8.8")),
            patch("urllib3.util.connection.create_connection", return_value=sock) as connect,
            crawl.ResearchSession() as session,
            session.get("http://school.example/news", stream=True) as response,
        ):
            self.assertEqual(list(response.iter_content(3)), [b"hel", b"lo"])
            self.assertEqual(connect.call_args.args[0], ("8.8.8.8", 80))
            self.assertIn(b"Host: school.example\r\n", sock.sendall.call_args.args[0])
