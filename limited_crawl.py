"""GET-only transport for one district in an ordinary user's research job."""
from __future__ import annotations

from ipaddress import IPv6Address, ip_address, ip_network
import re
import socket
from time import monotonic
from typing import Callable
from urllib.parse import urljoin, urlsplit

import requests
import urllib3


MAX_REQUESTS = 16  # Includes robots, redirects and failed attempts.
MAX_REDIRECTS = 4
MAX_SECONDS = 90
MAX_BYTES = 2 * 1024 * 1024
MAX_ROBOTS_BYTES = 512 * 1024
_V6_UNICAST = ip_network("2000::/3")


def _public_address(host: str, port: int) -> str:
    """Reject the entire answer set on mixed public/private DNS."""
    try:
        literal = ip_address(host)
    except ValueError:
        if (not re.fullmatch(r"[a-z0-9.-]+", host) or "." not in host
                or host.endswith((".localhost", ".internal", ".local", ".arpa"))):
            raise requests.RequestException("Invalid public hostname.") from None
        try:
            answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            addresses = [ip_address(row[4][0]) for row in answers]
        except (OSError, ValueError):
            raise requests.ConnectionError("Unable to resolve website.") from None
    else:
        addresses = [literal]
    if not addresses:
        raise requests.ConnectionError("No website address found.")
    for address in addresses:
        if (not address.is_global or address.is_multicast or address.is_reserved
                or isinstance(address, IPv6Address) and (
                    address not in _V6_UNICAST or address.scope_id
                    or address.sixtofour or address.teredo
                )):
            raise requests.RequestException("Website must have only public addresses.")
    return str(min(addresses, key=lambda ip: ip.version))


class _BoundedBody:
    """Stream through requests.Response.iter_content without automatic inflation."""

    def __init__(self, raw, deadline, cancelled, limit):
        self.raw = raw
        self.deadline = deadline
        self.cancelled = cancelled
        self.remaining = limit

    def stream(self, amt, decode_content=False):
        chunk_size = min(amt, 65536) if amt and amt > 0 else 65536
        check_at = monotonic() + 2
        read = getattr(self.raw, "read1", self.raw.read)
        try:
            while True:
                now = monotonic()
                if now >= self.deadline:
                    raise requests.Timeout("Research time limit reached.")
                if now >= check_at:
                    if self.cancelled and self.cancelled():
                        raise requests.RequestException("Research cancelled.")
                    check_at = now + 2
                data = read(min(chunk_size, self.remaining + 1), decode_content=False)
                if not data:
                    return
                self.remaining -= len(data)
                if self.remaining < 0:
                    raise requests.RequestException("Research page too large.")
                yield data
        except urllib3.exceptions.HTTPError:
            raise requests.ConnectionError("Unable to read website.") from None
        finally:
            self.close()

    def close(self):
        self.raw.close()
        self.release_conn()

    def release_conn(self):
        self.raw.release_conn()


class ResearchSession(requests.Session):
    """Single-worker session. Resolve, validate and pin every HTTP hop separately."""

    def __init__(self, cancel_requested: Callable[[], bool] | None = None):
        super().__init__()
        self.trust_env = False
        self.headers["User-Agent"] = "EdScanner/1.0"
        self._cancelled = cancel_requested
        self._deadline = monotonic() + MAX_SECONDS
        self._remaining = MAX_REQUESTS

    def _one_hop(self, request, timeout):
        if self._remaining <= 0 or monotonic() >= self._deadline:
            raise requests.Timeout("Research limit reached.")
        self._remaining -= 1
        if self._cancelled and self._cancelled():
            raise requests.RequestException("Research cancelled.")
        url = urlsplit(request.url)
        port = {"http": 80, "https": 443}.get(url.scheme)
        host = (url.hostname or "").removesuffix(".")
        if (request.method != "GET" or request.body is not None or not port
                or url.username is not None or url.port not in (None, port)
                or not host or "%" in host or len(request.url) > 4096):
            raise requests.RequestException("Only public HTTP(S) website pages are allowed.")
        address = _public_address(host, port)
        seconds = min(5, timeout if isinstance(timeout, (float, int)) else 5, self._deadline - monotonic())
        if seconds <= 0:
            raise requests.Timeout("Research time limit reached.")
        # Connect to a numeric address, retaining the original Host, SNI and
        # certificate identity. Never forward cookies, tokens or proxy settings.
        if url.scheme == "https":
            pool = urllib3.HTTPSConnectionPool(
                address, port, server_hostname=host, assert_hostname=host, cert_reqs="CERT_REQUIRED"
            )
        else:
            pool = urllib3.HTTPConnectionPool(address, port)
        request.headers = requests.structures.CaseInsensitiveDict({
            "Host": f"[{host}]" if ":" in host else host,
            "User-Agent": self.headers["User-Agent"],
            "Accept": "text/html, application/xhtml+xml, text/plain",
            "Accept-Encoding": "identity",
            "Connection": "close",
        })
        with pool:
            raw = pool.urlopen(
                "GET", request.path_url, headers=request.headers, timeout=seconds,
                assert_same_host=False, retries=False, redirect=False,
                preload_content=False, decode_content=False,
            )
            return self.get_adapter(request.url).build_response(request, raw)

    def send(self, request, **kwargs):
        # Session.resolve_redirects reads whole redirect bodies even in streaming
        # mode. Close each hop unread and prepare a fresh credential-free GET.
        history = []
        try:
            robots = urlsplit(request.url).path == "/robots.txt"
            while True:
                response = self._one_hop(request, kwargs.get("timeout"))
                if not response.is_redirect or not kwargs.get("allow_redirects", True):
                    break
                response.close()
                if len(history) >= MAX_REDIRECTS:
                    raise requests.TooManyRedirects("Research redirect limit reached.")
                history.append(response)
                target = urljoin(request.url, response.headers["Location"])
                request = requests.Request("GET", target).prepare()
        except (urllib3.exceptions.HTTPError, ValueError):
            raise requests.ConnectionError("Website request failed.") from None
        response.history = history
        limit = MAX_ROBOTS_BYTES if robots else MAX_BYTES
        size = response.headers.get("Content-Length")
        if size and (len(size) > 12 or not size.isdecimal() or int(size) > limit):
            response.close()
            raise requests.RequestException("Invalid or excessive website response size.")
        if ("pdf" in response.headers.get("Content-Type", "").lower()
                or urlsplit(request.url).path.lower().endswith(".pdf")):
            response.close()
            raise requests.RequestException("PDF downloads are disabled for this search.")
        if response.headers.get("Content-Encoding", "identity").strip().lower() != "identity":
            response.close()
            raise requests.RequestException("Unsupported website encoding.")
        response.raw = _BoundedBody(response.raw, self._deadline, self._cancelled, limit)
        if not kwargs.get("stream"):
            _ = response.content
        return response
