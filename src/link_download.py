"""
link_download.py — downloads a PDF/DOCX from a link given by a user, safely.

A link makes the server itself open a connection, so without care anyone could use it to reach
addresses only the server can reach: the app's own port on localhost, the office or home network,
or a cloud provider's metadata service (169.254.169.254). This is called SSRF. Against it:

- Only http:// and https:// links on the standard ports (80, 443), without a user name or password.
- The host name is looked up once, every address it has must be a public internet address, and
  the connection goes to exactly that checked address (a second lookup could give another one).
  HTTPS still checks the certificate against the host name.
- Redirects are followed by hand, at most MAX_REDIRECTS, and every new address is checked the same way.
- Limits on size (checked while reading, also for compressed answers), time and the first bytes:
  a page that does not start like a PDF or DOCX is not downloaded further.

Connections go directly to the server; proxy settings of the machine are not used.
"""
import email.message
import ipaddress
import os
import socket
import tempfile
import time
from dataclasses import dataclass
from urllib.parse import unquote, urljoin, urlsplit

import certifi
import urllib3

ALLOWED_SCHEMES = ("http", "https")
ALLOWED_PORTS = (80, 443)
DEFAULT_PORTS = {"http": 80, "https": 443}
MAX_URL_LENGTH = 2048
MAX_REDIRECTS = 5
CONNECT_TIMEOUT = 10        # seconds to open a connection
READ_TIMEOUT = 30           # seconds the server may stay silent
DEADLINE = 120              # seconds for the whole download, redirects included
READ_SIZE = 64 * 1024
SNIFF_BYTES = 1024          # a PDF's "%PDF-" header must be within its first 1024 bytes
# An honest client name: sites behind Cloudflare (w3.org, for example) refuse a request that claims
# to be Chrome but does not behave like it, and UNESCO's sites accept this name
USER_AGENT = "CHaRM-AI/1.0 (document downloader)"
REDIRECT_STATUSES = (301, 302, 303, 307, 308)

# English messages for the error codes (the web page shows its own Turkish/English text by code)
MESSAGES = {
    "invalid_url":     "The link is not valid. Use an http:// or https:// link.",
    "blocked_url":     "Links to local or private network addresses cannot be downloaded.",
    "download_failed": "The file could not be downloaded from the link.",
    "not_a_document":  "The link does not lead to a PDF or DOCX file.",
    "file_too_large":  "The file is larger than the limit for one file.",
    "downloads_busy":  "Too many downloads are running. Please try again in a minute.",
}

_NAT64 = ipaddress.ip_network("64:ff9b::/96")


class DownloadError(Exception):
    """A link that cannot be downloaded. `code` is a stable key the web page translates."""

    def __init__(self, code, message=None, status=400):
        super().__init__(message or MESSAGES.get(code, code))
        self.code = code
        self.status = status


@dataclass
class Download:
    """A downloaded document: a temporary file, deleted by close() (or at the end of a with block)."""
    name: str       # file name from the server or the link, ending in the extension of its content
    ext: str        # ".pdf" or ".docx", from the first bytes
    file: object    # temporary file, positioned at the start
    size: int
    url: str        # the link after redirects

    def close(self):
        self.file.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def is_public_address(address):
    """True only for an address on the public internet: not loopback, private, link-local
    (cloud metadata), shared (carrier NAT), multicast, reserved or documentation ranges, also when
    such an IPv4 address is written inside an IPv6 one (::ffff:127.0.0.1, 64:ff9b::a00:1, ...)."""
    try:
        ip = ipaddress.ip_address(str(address).split("%", 1)[0])
    except ValueError:
        return False
    if ip.version == 6:
        embedded = None
        if ip.ipv4_mapped is not None:
            embedded = ip.ipv4_mapped
        elif ip.sixtofour is not None:
            embedded = ip.sixtofour
        elif ip.teredo is not None:
            embedded = ip.teredo[1]
        elif ip in _NAT64 or int(ip) >> 32 == 0:  # NAT64, and the old IPv4-compatible ::a.b.c.d
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if embedded is not None and not is_public_address(embedded):
            return False
    return ip.is_global and not ip.is_multicast


def resolve(host, port):
    """Every address of host, in the order the system gives them."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(info[4][0] for info in infos))


def sniff(head):
    """The document type its first bytes show: ".pdf", ".docx" (a ZIP, checked fully later) or None."""
    if b"%PDF-" in head[:SNIFF_BYTES]:
        return ".pdf"
    if head.startswith(b"PK\x03\x04"):
        return ".docx"
    return None


def file_name(content_disposition, url, ext):
    """The server's file name (Content-Disposition), else the last part of the link's path,
    made to end in ext."""
    name = ""
    if content_disposition:
        message = email.message.Message()
        message["Content-Disposition"] = content_disposition
        try:
            name = message.get_filename() or ""
        except (ValueError, LookupError, TypeError):
            name = ""
    if not name.strip():
        name = unquote(urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1], errors="replace")
    name = name.replace("\\", "/").split("/")[-1].strip() or "document"
    stem, current = os.path.splitext(name)
    if current.lower() == ext:
        return name
    if current.lower() in (".pdf", ".docx"):
        return stem + ext
    return name + ext


@dataclass
class _Target:
    url: str
    scheme: str
    host: str       # ASCII (IDNA) host name or address
    port: int
    address: str    # the checked address the connection goes to
    path: str       # path and query sent to the server


class LinkDownloader:
    """Downloads documents from links. The tests give a resolver, an address check and ports of
    their own to reach a local test server; the app uses the defaults."""

    def __init__(self, resolver=resolve, address_allowed=is_public_address, ports=ALLOWED_PORTS,
                 clock=time.monotonic):
        self.resolver = resolver
        self.address_allowed = address_allowed
        self.ports = tuple(ports)
        self.clock = clock

    def download(self, url, max_bytes, deadline=DEADLINE):
        """Downloads the document at url (at most max_bytes) into a temporary file.
        Raises DownloadError with a code from MESSAGES."""
        url = self._normalize(url)
        ends_at = self.clock() + deadline
        for _ in range(MAX_REDIRECTS + 1):
            target = self._check(url)
            pool, response = self._request(target, ends_at)
            try:
                if response.status in REDIRECT_STATUSES:
                    location = response.headers.get("Location", "").strip()
                    if not location:
                        raise DownloadError("download_failed", "The server sent a redirect without an address.", 502)
                    url = self._normalize(urljoin(target.url, location), add_scheme=False)
                    continue
                if response.status != 200:
                    raise DownloadError("download_failed", f"The server answered with status {response.status}.", 502)
                return self._save(response, target.url, max_bytes, ends_at)
            finally:
                response.close()  # one connection per request; nothing is kept open
                pool.close()
        raise DownloadError("download_failed", "The link redirects too many times.", 502)

    # ── Checks ───────────────────────────────────────────────────────────────
    @staticmethod
    def _normalize(url, add_scheme=True):
        url = str(url or "").strip()
        if not url or len(url) > MAX_URL_LENGTH or any(ch.isspace() or ord(ch) < 32 for ch in url):
            raise DownloadError("invalid_url")
        if add_scheme and "://" not in url:
            url = "https://" + url  # "www.example.org/a.pdf" as typed by people
        return url

    def _check(self, url):
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            raise DownloadError("invalid_url")
        scheme = parts.scheme.lower()
        if scheme not in ALLOWED_SCHEMES or not parts.hostname:
            raise DownloadError("invalid_url")
        if parts.username is not None or parts.password is not None:
            raise DownloadError("invalid_url", "Links with a user name or password are not accepted.")
        port = port or DEFAULT_PORTS[scheme]
        if port not in self.ports:
            raise DownloadError("blocked_url", "Only links on the standard web ports (80, 443) are accepted.")
        host = parts.hostname.rstrip(".")
        try:
            host = host.encode("idna").decode("ascii") if not host.isascii() else host
        except UnicodeError:
            raise DownloadError("invalid_url")
        if not host:
            raise DownloadError("invalid_url")
        try:
            addresses = self.resolver(host, port)
        except (OSError, UnicodeError):
            raise DownloadError("download_failed", "The address of the link could not be found.", 502)
        if not addresses:
            raise DownloadError("download_failed", "The address of the link could not be found.", 502)
        # Every address must be public: a name that also points inside the network is refused
        if not all(self.address_allowed(address) for address in addresses):
            raise DownloadError("blocked_url")
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        return _Target(url, scheme, host, port, addresses[0], path)

    # ── Download ─────────────────────────────────────────────────────────────
    def _request(self, target, ends_at):
        left = ends_at - self.clock()
        if left <= 0:
            raise DownloadError("download_failed", "The download took too long.", 504)
        timeout = urllib3.Timeout(connect=min(CONNECT_TIMEOUT, left), read=min(READ_TIMEOUT, left))
        host_header = target.host if ":" not in target.host else f"[{target.host}]"
        if target.port != DEFAULT_PORTS[target.scheme]:
            host_header += f":{target.port}"
        headers = {"Host": host_header, "User-Agent": USER_AGENT, "Accept-Encoding": "identity",
                   "Accept": "application/pdf,application/vnd.openxmlformats-officedocument."
                             "wordprocessingml.document,*/*;q=0.5"}
        if target.scheme == "https":
            # Connect to the checked address; the certificate must still match the host name
            pool = urllib3.HTTPSConnectionPool(
                target.address, target.port, timeout=timeout, retries=False, maxsize=1,
                cert_reqs="CERT_REQUIRED", ca_certs=certifi.where(),
                server_hostname=target.host, assert_hostname=target.host)
        else:
            pool = urllib3.HTTPConnectionPool(target.address, target.port, timeout=timeout,
                                              retries=False, maxsize=1)
        try:
            return pool, pool.urlopen("GET", target.path, headers=headers, redirect=False, retries=False,
                                      preload_content=False, decode_content=True)
        except urllib3.exceptions.HTTPError as e:
            pool.close()
            raise DownloadError("download_failed", f"The server could not be reached ({type(e).__name__}).", 502)

    def _save(self, response, url, max_bytes, ends_at):
        length = response.headers.get("Content-Length", "")
        if length.isdigit() and int(length) > max_bytes:
            raise DownloadError("file_too_large", status=413)
        out = tempfile.TemporaryFile()
        try:
            size, head, ext = 0, b"", None
            while True:
                if self.clock() > ends_at:
                    raise DownloadError("download_failed", "The download took too long.", 504)
                try:
                    data = response.read(READ_SIZE, decode_content=True)
                except urllib3.exceptions.HTTPError as e:
                    raise DownloadError("download_failed", f"The download was interrupted ({type(e).__name__}).", 502)
                if not data:
                    break
                size += len(data)
                if size > max_bytes:  # counted after decompression, so a small compressed answer cannot grow past it
                    raise DownloadError("file_too_large", status=413)
                if ext is None:
                    head += data
                    if len(head) >= SNIFF_BYTES:
                        ext = sniff(head)
                        if ext is None:  # e.g. an HTML page: stop here instead of downloading it all
                            raise DownloadError("not_a_document")
                out.write(data)
            if ext is None:
                ext = sniff(head)
                if ext is None:
                    raise DownloadError("not_a_document")
            out.seek(0)
            name = file_name(response.headers.get("Content-Disposition", ""), url, ext)
            return Download(name=name, ext=ext, file=out, size=size, url=url)
        except BaseException:
            out.close()
            raise
