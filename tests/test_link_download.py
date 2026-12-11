"""
Tests for link_download.py: downloading a user's document from a link without letting the link
reach the server's own network (SSRF).

Downloads come from a small HTTP server inside the test on 127.0.0.1. The app would refuse that
address, so most tests give the downloader a fake name lookup ("docs.example.org" -> 127.0.0.1)
and an address check that allows only it; other tests check that the real rules refuse it.
Nothing goes to the internet.

Run from the project root:
    python -m unittest discover -s tests -v
"""
import gzip
import os
import socket
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from workspace_fakes import docx_bytes, pdf_bytes
import link_download
from link_download import DownloadError, LinkDownloader, file_name, is_public_address

MB = 1024 * 1024
PDF = pdf_bytes("page one", "page two")


class Handler(BaseHTTPRequestHandler):
    """Answers by path; `requests` records (path, headers) of every request."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.requests.append((self.path, dict(self.headers)))
        port = self.server.server_address[1]
        path = self.path.split("?")[0]
        try:
            if path in ("/doc.pdf", "/files/report"):
                self.answer(200, PDF, {"Content-Type": "application/pdf"})
            elif path == "/download":
                self.answer(200, PDF, {"Content-Disposition": "attachment; filename*=UTF-8''Rapor%20%C3%B6zet.pdf"})
            elif path == "/notes.docx":
                self.answer(200, docx_bytes())
            elif path == "/page.html":
                self.answer(200, b"<!DOCTYPE html><html>" + b"x" * 200_000, {"Content-Type": "text/html"})
            elif path == "/big.pdf":  # says it is large: refused before the body is read
                self.answer(200, b"%PDF-1.4\n", {"Content-Length": str(10 * MB)}, length=False)
            elif path == "/stream.pdf":  # no Content-Length: the size is only known while reading
                self.answer(200, b"%PDF-1.4\n" + b"x" * (3 * MB), length=False)
            elif path == "/bomb.pdf":  # small when compressed, 20 MB when unpacked
                self.answer(200, gzip.compress(b"%PDF-1.4\n" + b"\0" * (20 * MB)), {"Content-Encoding": "gzip"})
            elif path == "/redirect":
                self.answer(302, b"", {"Location": "/doc.pdf"})
            elif path == "/redirect-abs":
                self.answer(301, b"", {"Location": f"http://docs.example.org:{port}/notes.docx"})
            elif path == "/redirect-internal":
                self.answer(302, b"", {"Location": f"http://internal.test:{port}/doc.pdf"})
            elif path == "/redirect-file":
                self.answer(302, b"", {"Location": "file:///etc/passwd"})
            elif path == "/redirect-empty":
                self.answer(302, b"")
            elif path == "/loop":
                self.answer(302, b"", {"Location": "/loop"})
            elif path == "/slow.pdf":
                self.send_response(200)
                self.send_header("Content-Length", "1000")
                self.end_headers()
                self.wfile.write(b"%PDF-1.4\n")
                self.wfile.flush()
                time.sleep(1.5)
            else:
                self.answer(404, b"not found")
        except (ConnectionError, OSError):
            pass  # the downloader stopped reading, as it should

    def answer(self, status, body, headers=None, length=True):
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        if length and "Content-Length" not in (headers or {}):
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class LocalServerTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.server.requests = []
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(5)

    def setUp(self):
        self.server.requests.clear()
        self.lookups = []
        self.downloader = LinkDownloader(resolver=self.resolve, address_allowed=lambda a: a == "127.0.0.1",
                                         ports=(self.port,))

    def resolve(self, host, port):
        self.lookups.append(host)
        addresses = {"docs.example.org": ["127.0.0.1"], "internal.test": ["10.0.0.5"],
                     "mixed.test": ["127.0.0.1", "192.168.1.10"]}
        if host not in addresses:
            raise socket.gaierror("not found")
        return addresses[host]

    def url(self, path, host="docs.example.org"):
        return f"http://{host}:{self.port}{path}"

    def download(self, path, max_bytes=MB, **kwargs):
        return self.downloader.download(self.url(path, **kwargs), max_bytes)

    def assertRefused(self, code, path, max_bytes=MB, **kwargs):
        with self.assertRaises(DownloadError) as caught:
            with self.download(path, max_bytes, **kwargs):
                pass
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        return caught.exception


class DownloadTests(LocalServerTestCase):
    def test_pdf(self):
        with self.download("/doc.pdf") as download:
            self.assertEqual((download.name, download.ext, download.size), ("doc.pdf", ".pdf", len(PDF)))
            self.assertEqual(download.file.read(), PDF)
        # The connection went to the checked address with the link's host name
        path, headers = self.server.requests[0]
        self.assertEqual(path, "/doc.pdf")
        self.assertEqual(headers["Host"], f"docs.example.org:{self.port}")
        self.assertEqual(headers["Accept-Encoding"], "identity")

    def test_docx(self):
        with self.download("/notes.docx") as download:
            self.assertEqual((download.name, download.ext), ("notes.docx", ".docx"))

    def test_names(self):
        with self.download("/download?id=7") as download:
            self.assertEqual(download.name, "Rapor özet.pdf")  # from Content-Disposition
        with self.download("/files/report") as download:
            self.assertEqual(download.name, "report.pdf")      # the extension of its content is added

    def test_query_is_sent(self):
        with self.download("/doc.pdf?lang=tr&id=1"):
            pass
        self.assertEqual(self.server.requests[0][0], "/doc.pdf?lang=tr&id=1")

    def test_redirects_are_followed_and_checked(self):
        with self.download("/redirect") as download:
            self.assertEqual(download.name, "doc.pdf")
            self.assertEqual(download.url, self.url("/doc.pdf"))
        with self.download("/redirect-abs") as download:
            self.assertEqual(download.ext, ".docx")
        self.assertRefused("blocked_url", "/redirect-internal")
        self.assertIn("internal.test", self.lookups)
        self.assertRefused("invalid_url", "/redirect-file")
        self.assertRefused("download_failed", "/redirect-empty")
        self.assertRefused("download_failed", "/loop")
        self.assertEqual(sum(1 for path, _ in self.server.requests if path == "/loop"), link_download.MAX_REDIRECTS + 1)

    def test_internal_server_never_gets_a_request(self):
        self.server.requests.clear()
        self.assertRefused("blocked_url", "/redirect-internal")
        self.assertEqual([path for path, _ in self.server.requests], ["/redirect-internal"])  # not /doc.pdf

    def test_a_name_with_any_private_address_is_refused(self):
        self.assertRefused("blocked_url", "/doc.pdf", host="mixed.test")
        self.assertEqual(self.server.requests, [])

    def test_unknown_host(self):
        self.assertRefused("download_failed", "/doc.pdf", host="nowhere.test")

    def test_web_page_is_not_a_document(self):
        self.assertRefused("not_a_document", "/page.html", max_bytes=10 * MB)

    def test_size_limits(self):
        error = self.assertRefused("file_too_large", "/big.pdf")
        self.assertEqual(error.status, 413)
        self.assertRefused("file_too_large", "/stream.pdf")
        # Counted after unpacking: a small compressed answer cannot grow past the limit
        self.assertRefused("file_too_large", "/bomb.pdf")
        with self.download("/stream.pdf", max_bytes=4 * MB) as download:
            self.assertEqual(download.size, 9 + 3 * MB)

    def test_http_errors(self):
        self.assertRefused("download_failed", "/missing.pdf")

    def test_slow_server(self):
        started = time.monotonic()
        with self.assertRaises(DownloadError) as caught:
            self.downloader.download(self.url("/slow.pdf"), MB, deadline=0.5)
        self.assertEqual(caught.exception.code, "download_failed")
        self.assertLess(time.monotonic() - started, 1.4)


class RealRulesTests(LocalServerTestCase):
    """The app's own rules (real name lookup and address check) refuse the local test server."""

    def test_local_addresses_are_refused(self):
        downloader = LinkDownloader(ports=(self.port,))
        for host in ("127.0.0.1", "localhost", "[::1]", "0.0.0.0"):
            with self.subTest(host=host):
                with self.assertRaises(DownloadError) as caught:
                    downloader.download(f"http://{host}:{self.port}/doc.pdf", MB)
                self.assertEqual(caught.exception.code, "blocked_url")
        self.assertEqual(self.server.requests, [])

    def test_only_standard_ports(self):
        with self.assertRaises(DownloadError) as caught:
            LinkDownloader().download(f"http://127.0.0.1:{self.port}/doc.pdf", MB)
        self.assertEqual(caught.exception.code, "blocked_url")
        self.assertEqual(self.server.requests, [])


class UrlCheckTests(unittest.TestCase):
    """Links refused before any name lookup or connection."""

    def setUp(self):
        self.lookups = []
        self.downloader = LinkDownloader(resolver=self.resolve)

    def resolve(self, host, port):
        self.lookups.append((host, port))
        names = {"example.org": ["93.184.215.14"], "metadata.test": ["169.254.169.254"],
                 "intranet.test": ["10.1.2.3"], "v6.test": ["::ffff:192.168.0.1"]}
        return names.get(host, [host])  # an address stays itself

    def refused(self, url):
        with self.assertRaises(DownloadError) as caught:
            self.downloader.download(url, MB)
        return caught.exception.code

    def test_invalid_links(self):
        for url in ["", "   ", None, "ftp://example.org/a.pdf", "file:///etc/passwd", "javascript:alert(1)",
                    "http://", "https://exa mple.org/a.pdf", "https://example.org/a b.pdf", "https://example.org:99999/",
                    "https://user:secret@example.org/a.pdf", "https://example.org\n/a.pdf",
                    "https://example.org/" + "a" * 3000]:
            with self.subTest(url=url):
                self.assertEqual(self.refused(url), "invalid_url")
        self.assertEqual(self.lookups, [])

    def test_private_addresses_and_other_ports(self):
        for url in ["http://metadata.test/latest/meta-data/", "https://intranet.test/a.pdf", "http://v6.test/a.pdf",
                    "http://169.254.169.254/latest/meta-data/", "https://example.org:8443/a.pdf",
                    "http://example.org:22/", "http://example.org:6379/"]:
            with self.subTest(url=url):
                self.assertEqual(self.refused(url), "blocked_url")

    def test_link_without_scheme_uses_https(self):
        with mock.patch.object(link_download.urllib3, "HTTPSConnectionPool", FakePool):
            with self.downloader.download("example.org/a.pdf", MB) as download:
                self.assertEqual(download.url, "https://example.org/a.pdf")
        self.assertEqual(self.lookups, [("example.org", 443)])

    def test_https_connects_to_the_checked_address_and_checks_the_certificate(self):
        FakePool.made.clear()
        with mock.patch.object(link_download.urllib3, "HTTPSConnectionPool", FakePool):
            with self.downloader.download("https://Example.org/files/a.pdf?x=1", MB):
                pass
        pool = FakePool.made[0]
        self.assertEqual(pool.host, "93.184.215.14")
        self.assertEqual(pool.kwargs["server_hostname"], "example.org")
        self.assertEqual(pool.kwargs["assert_hostname"], "example.org")
        self.assertEqual(pool.kwargs["cert_reqs"], "CERT_REQUIRED")
        self.assertEqual(pool.request[0], "/files/a.pdf?x=1")
        self.assertEqual(pool.request[1]["Host"], "example.org")
        self.assertTrue(pool.closed)


class FakeResponse:
    def __init__(self, body):
        self.status = 200
        self.headers = {"Content-Length": str(len(body))}
        self.body = body

    def read(self, amount, decode_content=True):
        data, self.body = self.body[:amount], self.body[amount:]
        return data

    def close(self):
        pass


class FakePool:
    made = []

    def __init__(self, host, port, **kwargs):
        self.host, self.port, self.kwargs = host, port, kwargs
        self.closed = False
        FakePool.made.append(self)

    def urlopen(self, method, path, headers, **kwargs):
        self.request = (path, headers)
        return FakeResponse(PDF)

    def close(self):
        self.closed = True


class AddressTests(unittest.TestCase):
    def test_public_addresses(self):
        for address in ["8.8.8.8", "93.184.215.14", "2606:4700:4700::1111", "::ffff:8.8.8.8", "64:ff9b::808:808"]:
            with self.subTest(address=address):
                self.assertTrue(is_public_address(address))

    def test_local_and_private_addresses(self):
        for address in ["127.0.0.1", "127.1.2.3", "10.0.0.1", "172.16.5.4", "192.168.1.1", "169.254.169.254",
                        "100.64.0.1", "0.0.0.0", "255.255.255.255", "224.0.0.1", "239.255.255.250", "198.18.0.1",
                        "192.0.2.1", "240.0.0.1", "::1", "::", "fe80::1", "fe80::1%12", "fc00::1", "fd12:3456::1",
                        "ff02::1", "2001:db8::1", "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::7f00:1",
                        "64:ff9b::7f00:1", "64:ff9b::a00:1", "2002:7f00:1::1", "2002:c0a8:101::1", "not an address"]:
            with self.subTest(address=address):
                self.assertFalse(is_public_address(address))


class FileNameTests(unittest.TestCase):
    def test_file_names(self):
        cases = [
            ('attachment; filename="Report 2024.pdf"', "https://a.org/x", ".pdf", "Report 2024.pdf"),
            ("attachment; filename*=UTF-8''G%C3%B6reme.pdf", "https://a.org/x", ".pdf", "Göreme.pdf"),
            ("", "https://a.org/docs/Y%C3%B6netim%20Plan%C4%B1.pdf", ".pdf", "Yönetim Planı.pdf"),
            ("", "https://a.org/", ".pdf", "document.pdf"),
            ("", "https://a.org/get.php?id=3", ".pdf", "get.php.pdf"),
            ("", "https://a.org/notes.pdf", ".docx", "notes.docx"),     # named PDF, but a Word file
            ('attachment; filename="../../evil.pdf"', "https://a.org/x", ".pdf", "evil.pdf"),
            ("inline", "https://a.org/a.PDF", ".pdf", "a.PDF"),
        ]
        for header, url, ext, expected in cases:
            with self.subTest(header=header, url=url):
                self.assertEqual(file_name(header, url, ext), expected)

    def test_sniff(self):
        self.assertEqual(link_download.sniff(PDF), ".pdf")
        self.assertEqual(link_download.sniff(b"\xef\xbb\xbf\n%PDF-1.7"), ".pdf")
        self.assertEqual(link_download.sniff(docx_bytes()), ".docx")
        self.assertIsNone(link_download.sniff(b"<!DOCTYPE html>"))


if __name__ == "__main__":
    unittest.main()
