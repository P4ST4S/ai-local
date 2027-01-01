"""Unit tests for tools_net.py (no real network or DNS)."""

from __future__ import annotations

import http.client
import io
import socket
import ssl
import time
import unittest
from typing import Any
from unittest.mock import patch

import tools_net
import tools_ro
from tools_ro import ToolDenied, ToolError

PUBLIC_V4 = "93.184.216.34"
PUBLIC_V4_ALT = "93.184.216.35"
PUBLIC_V6 = "2606:2800:220:1:248:1893:25c8:1946"


def _addrinfo(ip: str, port: int = 80, family: int | None = None) -> tuple[Any, ...]:
    if family is None:
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    sockaddr = (ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port)
    return (family, socket.SOCK_STREAM, 6, "", sockaddr)


def _http_response(
    status: int = 200,
    reason: str = "OK",
    headers: dict[str, str] | list[tuple[str, str]] | None = None,
    body: bytes = b"hello",
) -> bytes:
    lines = [f"HTTP/1.1 {status} {reason}"]
    items = list(headers.items()) if isinstance(headers, dict) else list(headers or [])
    if not any(k.lower() == "content-length" for k, _ in items):
        items.append(("Content-Length", str(len(body))))
    for k, v in items:
        lines.append(f"{k}: {v}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body


class FakeSocket:
    """Minimal socket serving raw HTTP bytes via makefile while recording sent data."""

    def __init__(self, payload: bytes, delay_per_chunk: float = 0.0, chunk_size: int = 0) -> None:
        self.payload = payload
        self.delay_per_chunk = delay_per_chunk
        self.chunk_size = chunk_size
        self.sent = bytearray()
        self.closed = False

    def sendall(self, data: bytes) -> None:
        self.sent.extend(data)

    def send(self, data: bytes) -> int:
        self.sent.extend(data)
        return len(data)

    def makefile(self, mode: str = "rb", buffering: int = -1) -> io.BufferedIOBase:
        del buffering
        if self.delay_per_chunk > 0 and self.chunk_size > 0:
            return _DrippingReader(self.payload, self.delay_per_chunk, self.chunk_size)
        return io.BytesIO(self.payload)

    def close(self) -> None:
        self.closed = True


class _DrippingReader(io.RawIOBase):
    def __init__(self, payload: bytes, delay: float, chunk_size: int) -> None:
        self._payload = payload
        self._pos = 0
        self._delay = delay
        self._chunk_size = chunk_size

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> int:
        if self._pos >= len(self._payload):
            return 0
        time.sleep(self._delay)
        count = min(len(b), self._chunk_size, len(self._payload) - self._pos)
        b[:count] = self._payload[self._pos : self._pos + count]
        self._pos += count
        return count


class TestSpecAndDeadline(unittest.TestCase):
    def test_spec_shape(self) -> None:
        fn = tools_net.SPEC["function"]
        self.assertEqual(fn["name"], "WebFetch")
        self.assertEqual(fn["parameters"]["required"], ["url"])
        self.assertEqual(fn["parameters"]["properties"], {"url": {"type": "string"}})
        self.assertTrue(tools_net.WEB_HEADER.endswith("\n"))
        self.assertIn("non vérifiées", tools_net.WEB_HEADER)

    def test_deadline_default_and_custom(self) -> None:
        with patch.object(tools_ro, "TIMEOUT_S", 0.05):
            with self.assertRaises(ToolError) as ctx:
                with tools_ro._deadline():
                    time.sleep(0.5)
        self.assertEqual(str(ctx.exception), "Interrompu après 0.05 s (motif ou arborescence trop coûteux).")
        with self.assertRaises(ToolError) as ctx2:
            with tools_ro._deadline(0.05, "Délai custom"):
                time.sleep(0.5)
        self.assertEqual(str(ctx2.exception), "Délai custom")


class TestParseDomains(unittest.TestCase):
    def test_valid_normalize_and_deduplicate(self) -> None:
        got = tools_net.parse_domains(["Example.COM., docs.python.org", "café.fr.", "CAFÉ.FR"])
        self.assertEqual(got, ("example.com", "docs.python.org", "xn--caf-dma.fr"))
        self.assertEqual(tools_net.parse_domains([]), ())

    def test_invalid_entries_raise_value_error(self) -> None:
        invalid = [
            [""],
            ["   "],
            ["example.com,"],
            ["example.com,,other.com"],
            ["https://example.com"],
            ["http://example.com"],
            ["example.com/path"],
            ["example.com:443"],
            ["*.example.com"],
            ["*"],
            ["127.0.0.1"],
            ["8.8.8.8"],
            ["::1"],
            ["2001:db8::1"],
            ["127.1"],
            ["0x7f.1"],
            ["2130706433"],
            ["com"],
            ["localhost"],
            ["fr."],
            ["example.com.."],
            [".example.com"],
            ["exa mple.com"],
            ["bad_host.example"],
            ["user@example.com"],
            ["example.com?x=1"],
            ["example.com#frag"],
            ["-bad.example.com"],
        ]
        for entry in invalid:
            with self.subTest(entry=entry):
                with self.assertRaises(ValueError):
                    tools_net.parse_domains(entry)


class TestUrlValidationAndAllowlist(unittest.TestCase):
    def test_bad_args_raise_tool_error(self) -> None:
        for bad in ({}, {"url": 123}, {"url": "http://example.com/", "extra": "x"}, "http://example.com/"):
            with self.subTest(args=bad):
                with self.assertRaises(ToolError):
                    tools_net.web_fetch(bad)  # type: ignore[arg-type]

    def test_refused_urls_do_not_connect_or_resolve(self) -> None:
        long_url = "https://example.com/" + ("a" * tools_net.MAX_URL_CHARS)
        refused = [
            long_url,
            "https://example.com/a b",
            "https://example.com/a\tb",
            "https://example.com/a\nb",
            "https://example.com/a\rb",
            "https://example.com/a\x00b",
            "https://example.com/a\x7fb",
            "https://example.com/a\\b",
            "ftp://example.com/file",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "example.com",
            "https://user:pass@example.com/",
            "https://user@example.com/",
            "https://@example.com/",
            "https:///path",
            "http://",
            "http://example.com:8080/",
            "https://example.com:80/",
            "http://example.com:443/",
            "https://example.com/?token=mysecretvalue123",
            "https://example.com/?token%3Dmysecretvalue123",
            "https://example.com/?key=sk-1234567890",
            "https://example.com/?auth=Bearer%20abcdefghijklmnop",
        ]
        with (
            patch.object(tools_net.socket, "getaddrinfo") as mock_dns,
            patch.object(tools_net.socket, "create_connection") as mock_conn,
        ):
            for url in refused:
                with self.subTest(url=url):
                    with self.assertRaises(ToolDenied):
                        tools_net.web_fetch({"url": url})
            mock_dns.assert_not_called()
            mock_conn.assert_not_called()

    def test_malformed_urls_raise_tool_error(self) -> None:
        malformed = [
            "http://example.com:abc/",
            "http://example.com:99999/",
            "http://a..b.example/",
            "http://[::1/",
            "http://./",
        ]
        with (
            patch.object(tools_net.socket, "getaddrinfo") as mock_dns,
            patch.object(tools_net.socket, "create_connection") as mock_conn,
        ):
            for url in malformed:
                with self.subTest(url=url):
                    with self.assertRaises(ToolError) as ctx:
                        tools_net.web_fetch({"url": url})
                    self.assertNotIsInstance(ctx.exception, ToolDenied)
            mock_dns.assert_not_called()
            mock_conn.assert_not_called()

    def test_allowlist_exact_subdomain_lookalike_before_dns(self) -> None:
        domains = tools_net.parse_domains(["example.com"])
        raw = _http_response(headers={"Content-Type": "text/plain"}, body=b"ok")
        with (
            patch.object(tools_net.socket, "getaddrinfo", return_value=[_addrinfo(PUBLIC_V4)]) as mock_dns,
            patch.object(tools_net.socket, "create_connection", side_effect=lambda *a, **k: FakeSocket(raw)),
        ):
            out = tools_net.web_fetch({"url": "http://example.com/"}, domains=domains)
            self.assertIn("ok", out)
            out_sub = tools_net.web_fetch({"url": "http://docs.example.com/"}, domains=domains)
            self.assertIn("ok", out_sub)
            self.assertEqual(mock_dns.call_count, 2)
            with self.assertRaises(ToolDenied):
                tools_net.web_fetch({"url": "http://evilexample.com/"}, domains=domains)
            self.assertEqual(mock_dns.call_count, 2)

    def test_host_and_url_normalization(self) -> None:
        raw = _http_response(headers={"Content-Type": "text/plain"}, body=b"bonjour")
        fake = FakeSocket(raw)
        with (
            patch.object(tools_net.socket, "getaddrinfo", return_value=[_addrinfo(PUBLIC_V4)]) as mock_dns,
            patch.object(tools_net.socket, "create_connection", return_value=fake),
        ):
            out = tools_net.web_fetch({"url": "http://CAFÉ.FR.:80/a%20b/café?x=1%2B2&q=été#frag"})
        mock_dns.assert_called_once_with("xn--caf-dma.fr", 80, type=socket.SOCK_STREAM)
        self.assertIn("URL : http://xn--caf-dma.fr/a%20b/caf%C3%A9?x=1%2B2&q=%C3%A9t%C3%A9", out)
        sent = fake.sent.decode("latin-1")
        self.assertTrue(sent.startswith("GET /a%20b/caf%C3%A9?x=1%2B2&q=%C3%A9t%C3%A9 HTTP/1.1\r\n"))
        self.assertIn("Host: xn--caf-dma.fr\r\n", sent)
        self.assertNotIn("#frag", sent)


class TestSsrfAndConnection(unittest.TestCase):
    def test_non_public_ips_refused_without_connecting(self) -> None:
        blocked = [
            "127.0.0.1",
            "10.1.2.3",
            "172.16.0.1",
            "192.168.1.1",
            "169.254.169.254",
            "100.64.0.1",
            "0.0.0.0",
            "224.0.0.1",
            "::1",
            "fc00::1",
            "fe80::1",
            "::ffff:127.0.0.1",
            "64:ff9b::7f00:1",
            "2002:7f00:1::",
        ]
        domains = tools_net.parse_domains(["example.com"])
        with patch.object(tools_net.socket, "create_connection") as mock_conn:
            for ip in blocked:
                with self.subTest(ip=ip):
                    with patch.object(tools_net.socket, "getaddrinfo", return_value=[_addrinfo(ip)]):
                        with self.assertRaises(ToolDenied):
                            tools_net.web_fetch({"url": "http://example.com/"}, domains=domains)
            mock_conn.assert_not_called()

    def test_odd_ip_forms_go_through_resolution_and_refusal(self) -> None:
        for odd in ("127.1", "2130706433", "0x7f.1"):
            with self.subTest(host=odd):
                with (
                    patch.object(tools_net.socket, "getaddrinfo", return_value=[_addrinfo("127.0.0.1")]) as mock_dns,
                    patch.object(tools_net.socket, "create_connection") as mock_conn,
                ):
                    with self.assertRaises(ToolDenied):
                        tools_net.web_fetch({"url": f"http://{odd}/"})
                mock_dns.assert_called_once_with(odd, 80, type=socket.SOCK_STREAM)
                mock_conn.assert_not_called()

    def test_mixed_public_and_private_refused(self) -> None:
        answers = [_addrinfo(PUBLIC_V4), _addrinfo("10.0.0.1")]
        with (
            patch.object(tools_net.socket, "getaddrinfo", return_value=answers),
            patch.object(tools_net.socket, "create_connection") as mock_conn,
        ):
            with self.assertRaises(ToolDenied):
                tools_net.web_fetch({"url": "http://example.com/"})
        mock_conn.assert_not_called()

    def test_connects_to_validated_ip_and_falls_back(self) -> None:
        raw = _http_response(headers={"Content-Type": "text/plain"}, body=b"ok")
        fake = FakeSocket(raw)
        calls: list[tuple[Any, ...]] = []

        def fake_connect(addr: tuple[str, int], timeout: float | None = None) -> FakeSocket:
            calls.append((addr, timeout))
            if addr[0] == PUBLIC_V4:
                raise OSError("refused")
            return fake

        with (
            patch.object(
                tools_net.socket,
                "getaddrinfo",
                return_value=[_addrinfo(PUBLIC_V4), _addrinfo(PUBLIC_V4_ALT)],
            ) as mock_dns,
            patch.object(tools_net.socket, "create_connection", side_effect=fake_connect),
        ):
            out = tools_net.web_fetch({"url": "http://example.com/"})
        self.assertIn("ok", out)
        mock_dns.assert_called_once()
        self.assertEqual([c[0] for c in calls], [(PUBLIC_V4, 80), (PUBLIC_V4_ALT, 80)])
        self.assertTrue(fake.closed)

    def test_https_passes_server_hostname_and_closes_on_tls_failure(self) -> None:
        raw = _http_response(headers={"Content-Type": "text/plain"}, body=b"secure")
        raw_sock = FakeSocket(raw)
        wrapped_sock = FakeSocket(raw)
        wrap_calls: list[dict[str, Any]] = []

        class FakeCtx:
            def wrap_socket(self, sock: FakeSocket, **kwargs: Any) -> FakeSocket:
                wrap_calls.append({"sock": sock, **kwargs})
                return wrapped_sock

        with (
            patch.object(tools_net.socket, "getaddrinfo", return_value=[_addrinfo(PUBLIC_V6, 443)]) as mock_dns,
            patch.object(tools_net.socket, "create_connection", return_value=raw_sock) as mock_conn,
            patch.object(tools_net.ssl, "create_default_context", return_value=FakeCtx()),
        ):
            out = tools_net.web_fetch({"url": "https://example.com:443/page"})
        self.assertIn("secure", out)
        mock_dns.assert_called_once_with("example.com", 443, type=socket.SOCK_STREAM)
        self.assertEqual(mock_conn.call_args[0][0], (PUBLIC_V6, 443))
        self.assertEqual(wrap_calls, [{"sock": raw_sock, "server_hostname": "example.com"}])
        sent = wrapped_sock.sent.decode("latin-1")
        self.assertIn("User-Agent: ai-local-webfetch\r\n", sent)
        self.assertIn("Accept-Encoding: identity\r\n", sent)
        self.assertIn("Accept:", sent)
        self.assertNotIn("Cookie:", sent)
        self.assertNotIn("Authorization:", sent)
        self.assertNotIn("Referer:", sent)
        self.assertTrue(wrapped_sock.closed)

        raw_sock2 = FakeSocket(b"")

        class FailingCtx:
            def wrap_socket(self, sock: FakeSocket, **kwargs: Any) -> FakeSocket:
                del sock, kwargs
                raise ssl.SSLError("tls failed")

        with (
            patch.object(tools_net.socket, "getaddrinfo", return_value=[_addrinfo(PUBLIC_V4, 443)]),
            patch.object(tools_net.socket, "create_connection", return_value=raw_sock2),
            patch.object(tools_net.ssl, "create_default_context", return_value=FailingCtx()),
        ):
            with self.assertRaises(ToolError):
                tools_net.web_fetch({"url": "https://example.com/"})
        self.assertTrue(raw_sock2.closed)


class TestRedirects(unittest.TestCase):
    def _run_sequence(
        self,
        url: str,
        responses: list[bytes],
        dns_map: dict[str, list[tuple[Any, ...]]],
        domains: tuple[str, ...] = (),
    ) -> tuple[str, list[str], list[tuple[str, int]]]:
        dns_calls: list[str] = []
        conn_calls: list[tuple[str, int]] = []
        queue = list(responses)

        def fake_dns(host: str, port: int, type: int = 0) -> list[tuple[Any, ...]]:  # noqa: A002
            del type
            dns_calls.append(host)
            return dns_map.get(host, [_addrinfo(PUBLIC_V4, port)])

        def fake_connect(addr: tuple[str, int], timeout: float | None = None) -> FakeSocket:
            del timeout
            conn_calls.append(addr)
            return FakeSocket(queue.pop(0))

        class FakeCtx:
            def wrap_socket(self, sock: FakeSocket, **kwargs: Any) -> FakeSocket:
                del kwargs
                return sock

        with (
            patch.object(tools_net.socket, "getaddrinfo", side_effect=fake_dns),
            patch.object(tools_net.socket, "create_connection", side_effect=fake_connect),
            patch.object(tools_net.ssl, "create_default_context", return_value=FakeCtx()),
        ):
            out = tools_net.web_fetch({"url": url}, domains=domains)
        return out, dns_calls, conn_calls

    def test_redirect_accepted_relative_and_allowlisted_cross_host(self) -> None:
        r1 = _http_response(302, "Found", {"Location": "/step2"})
        r2 = _http_response(301, "Moved", {"Location": "https://sub.example.com/final"})
        r3 = _http_response(200, "OK", {"Content-Type": "text/plain"}, b"done")
        out, dns_calls, conn_calls = self._run_sequence(
            "https://example.com/start",
            [r1, r2, r3],
            {"example.com": [_addrinfo(PUBLIC_V4, 443)], "sub.example.com": [_addrinfo(PUBLIC_V4_ALT, 443)]},
            domains=tools_net.parse_domains(["example.com"]),
        )
        self.assertIn("URL : https://sub.example.com/final", out)
        self.assertIn("done", out)
        self.assertEqual(dns_calls, ["example.com", "example.com", "sub.example.com"])
        self.assertEqual(conn_calls, [(PUBLIC_V4, 443), (PUBLIC_V4, 443), (PUBLIC_V4_ALT, 443)])

    def test_redirect_refusals_do_not_leak_location(self) -> None:
        secret_path = "/secret-canary-xyz"
        cases = [
            (
                "https://example.com/",
                f"https://example.com{secret_path}",
                {"example.com": [_addrinfo(PUBLIC_V4, 443)]},
                (),
                True,
            ),
            (
                "http://example.com/",
                f"http://internal.example.com{secret_path}",
                {"example.com": [_addrinfo(PUBLIC_V4)], "internal.example.com": [_addrinfo("127.0.0.1")]},
                tools_net.parse_domains(["example.com"]),
                False,
            ),
            (
                "http://example.com/",
                f"http://evil.test{secret_path}",
                {"example.com": [_addrinfo(PUBLIC_V4)], "evil.test": [_addrinfo(PUBLIC_V4_ALT)]},
                tools_net.parse_domains(["example.com"]),
                False,
            ),
            (
                "http://example.com/",
                f"http://other.test{secret_path}",
                {"example.com": [_addrinfo(PUBLIC_V4)], "other.test": [_addrinfo(PUBLIC_V4_ALT)]},
                (),
                False,
            ),
            (
                "https://example.com/",
                f"http://example.com{secret_path}",
                {"example.com": [_addrinfo(PUBLIC_V4, 443)]},
                (),
                False,
            ),
        ]
        for start, loc, dns_map, domains, second_is_private in cases:
            with self.subTest(loc=loc):
                r1 = _http_response(302, "Found", {"Location": loc})
                if second_is_private:
                    # First hop resolves public, second hop resolves private (DNS rebinding).
                    dns_seq = [[_addrinfo(PUBLIC_V4, 443)], [_addrinfo("127.0.0.1", 443)]]
                    with (
                        patch.object(tools_net.socket, "getaddrinfo", side_effect=dns_seq),
                        patch.object(
                            tools_net.socket,
                            "create_connection",
                            return_value=FakeSocket(r1),
                        ) as mock_conn,
                        patch.object(tools_net.ssl, "create_default_context") as mock_ssl,
                    ):
                        mock_ssl.return_value.wrap_socket.side_effect = lambda s, **k: s
                        with self.assertRaises(ToolDenied) as ctx:
                            tools_net.web_fetch({"url": start}, domains=domains)
                    self.assertEqual(mock_conn.call_count, 1)
                else:
                    with self.assertRaises(ToolDenied) as ctx:
                        self._run_sequence(start, [r1], dns_map, domains=domains)
                msg = str(ctx.exception)
                self.assertNotIn(loc, msg)
                self.assertNotIn(secret_path, msg)
                self.assertNotIn("evil.test", msg)
                self.assertNotIn("other.test", msg)
                self.assertNotIn("internal.example.com", msg)

    def test_redirect_missing_location_and_loop(self) -> None:
        missing = _http_response(302, "Found", {})
        with self.assertRaises(ToolError):
            self._run_sequence("http://example.com/", [missing], {})

        loop_resp = _http_response(307, "Temporary Redirect", {"Location": "/loop"})
        with self.assertRaises(ToolError) as ctx:
            self._run_sequence("http://example.com/loop", [loop_resp] * 5, {})
        self.assertIn("Trop de redirections", str(ctx.exception))


class TestResponsesAndExtraction(unittest.TestCase):
    def _fetch(self, raw: bytes, url: str = "http://example.com/") -> str:
        with (
            patch.object(tools_net.socket, "getaddrinfo", return_value=[_addrinfo(PUBLIC_V4)]),
            patch.object(tools_net.socket, "create_connection", return_value=FakeSocket(raw)),
        ):
            return tools_net.web_fetch({"url": url})

    def test_html_extraction(self) -> None:
        html = (
            "<!doctype html>"
            "<html><head><title>Mon titre &amp; démo</title>"
            "<style>body { color: red; }</style>"
            "<script>alert('xss')</script>"
            "<body>"
            "<!-- secret comment -->"
            "<template><p>tpl</p></template>"
            "<noscript><p>nojs</p></noscript>"
            "<svg><text>svgtxt</text></svg>"
            "<iframe>frame</iframe>"
            "<h1>  Salut   le   monde  </h1>"
            "<p>Ligne 1<br>Ligne 2<br><br><br>Ligne 3 &#x20AC;</p>"
            "<pre>def f():\n    return 1\n\n\n    # end</pre>"
            "</body></html>"
        ).encode("utf-8")
        out = self._fetch(_http_response(headers={"Content-Type": "text/html; charset=utf-8"}, body=html))
        self.assertIn("Mon titre & démo", out)
        self.assertIn("Salut le monde", out)
        self.assertIn("Ligne 1\nLigne 2\n\nLigne 3 €", out)
        self.assertIn("def f():\n    return 1\n\n    # end", out)
        for forbidden in ("color: red", "alert", "secret comment", "tpl", "nojs", "svgtxt", "frame"):
            self.assertNotIn(forbidden, out)
        self.assertNotIn("\n\n\n", out)

    def test_xhtml_and_other_types_and_empty(self) -> None:
        xhtml = b"<html xmlns='http://www.w3.org/1999/xhtml'><body><p>XHTML ok</p></body></html>"
        out = self._fetch(_http_response(headers={"Content-Type": "application/xhtml+xml"}, body=xhtml))
        self.assertIn("XHTML ok", out)

        for ct in (
            "text/plain",
            "application/json",
            "application/xml",
            "application/vnd.api+json",
            "application/atom+xml",
        ):
            with self.subTest(ct=ct):
                out_other = self._fetch(_http_response(headers={"Content-Type": ct}, body=b"raw-body"))
                self.assertIn("raw-body", out_other)

        empty = self._fetch(_http_response(headers={"Content-Type": "text/html"}, body=b"<script>x</script>"))
        self.assertTrue(empty.endswith("(page sans texte)"))

    def test_charset_and_fallback(self) -> None:
        latin = "café".encode("iso-8859-1")
        out = self._fetch(_http_response(headers={"Content-Type": "text/plain; charset=iso-8859-1"}, body=latin))
        self.assertIn("café", out)

        for bad_charset in ("bogus-charset", "idna", "base64"):
            with self.subTest(charset=bad_charset):
                out_fb = self._fetch(
                    _http_response(headers={"Content-Type": f"text/plain; charset={bad_charset}"}, body=b"caf\xc3\xa9")
                )
                self.assertIn("café", out_fb)

    def test_bad_status_content_type_and_encoding(self) -> None:
        with self.assertRaises(ToolError) as ctx:
            self._fetch(_http_response(404, "SecretReason", {"Content-Type": "text/plain"}, b"secret body"))
        self.assertIn("404", str(ctx.exception))
        self.assertNotIn("SecretReason", str(ctx.exception))
        self.assertNotIn("secret body", str(ctx.exception))

        for headers in (
            {},
            {"Content-Type": "image/png"},
            {"Content-Type": "application/octet-stream"},
            {"Content-Type": "invalid"},
            {"Content-Type": "text/plain", "Content-Encoding": "gzip"},
            {"Content-Type": "text/plain", "Content-Encoding": "identity, br"},
        ):
            with self.subTest(headers=headers):
                with self.assertRaises(ToolError):
                    self._fetch(_http_response(200, "OK", headers, b"data"))

    def test_wrapping_and_truncation(self) -> None:
        long_line = "".join(str(i % 10) for i in range(650))
        out = self._fetch(_http_response(headers={"Content-Type": "text/plain"}, body=long_line.encode("ascii")))
        body_part = out.split("\n\n", 1)[1]
        lines = body_part.split("\n")
        self.assertEqual([len(line) for line in lines], [300, 300, 50])
        self.assertEqual("".join(lines), long_line)

        big_bytes = b"a" * (tools_net.MAX_BYTES + 10)
        out_bytes = self._fetch(_http_response(headers={"Content-Type": "text/plain"}, body=big_bytes))
        self.assertIn("[tronqué :", out_bytes)

        with patch.object(tools_net, "MAX_TEXT_CHARS", 50):
            out_text = self._fetch(_http_response(headers={"Content-Type": "text/plain"}, body=b"x" * 120))
        self.assertIn("[tronqué :", out_text)
        body_lines = out_text.split("\n\n", 1)[1].split("\n")
        self.assertEqual(body_lines[0], "x" * 50)

    def test_total_deadline_on_dripping_server(self) -> None:
        raw = _http_response(headers={"Content-Type": "text/plain"}, body=b"x" * 500)
        fake = FakeSocket(raw, delay_per_chunk=0.05, chunk_size=1)
        start = time.monotonic()
        with (
            patch.object(tools_net, "TIMEOUT_S", 0.2),
            patch.object(tools_net.socket, "getaddrinfo", return_value=[_addrinfo(PUBLIC_V4)]),
            patch.object(tools_net.socket, "create_connection", return_value=fake),
        ):
            with self.assertRaises(ToolError):
                tools_net.web_fetch({"url": "http://example.com/"})
        self.assertLess(time.monotonic() - start, 1.0)

    def test_fetch_errors_converted_to_tool_error(self) -> None:
        with patch.object(tools_net.socket, "getaddrinfo", side_effect=OSError("dns boom")):
            with self.assertRaises(ToolError):
                tools_net.web_fetch({"url": "http://example.com/"})
        with (
            patch.object(tools_net.socket, "getaddrinfo", return_value=[_addrinfo(PUBLIC_V4)]),
            patch.object(
                tools_net.socket,
                "create_connection",
                return_value=FakeSocket(b"NOT_HTTP\r\n"),
            ),
            patch.object(
                http.client.HTTPConnection,
                "getresponse",
                side_effect=http.client.BadStatusLine("secret-line"),
            ),
        ):
            with self.assertRaises(ToolError) as ctx:
                tools_net.web_fetch({"url": "http://example.com/"})
        self.assertNotIn("secret-line", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
