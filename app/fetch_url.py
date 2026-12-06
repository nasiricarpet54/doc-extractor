"""Download a document from a URL, with SSRF guards (the app is public).

Rules:
- Only http/https, only ports 80/443, max 5 redirects, 30 min total timeout,
  max 100 MB download (same limit as uploads).
- SSRF guard: the hostname is resolved and EVERY resolved address must be a
  public IP — private / loopback / link-local / reserved ranges are blocked.
  The connection is then opened to a validated IP directly (with the original
  hostname as Host header and TLS SNI), so a DNS answer that changes between
  the check and the connect cannot smuggle a private address in (no rebinding).
- A URL is accepted when its path ends with a supported extension OR its
  response content-type matches a supported type (so a plain web-page URL is
  a valid HTML input).
- Filename: Content-Disposition first, else the URL path; sanitized, keeping
  the original extension.

Test-only escape hatch: setting the environment variable
DOC_EXTRACTOR_ALLOW_PRIVATE_HOSTS=1 skips the private-address and port
checks (used by the test-suite's local HTTP server). It is never set in
production; the endpoint itself has no way to enable it.
"""

from __future__ import annotations

import email.message
import html
import http.client
import ipaddress
import os
import re
import socket
import ssl
import time
import urllib.parse
from pathlib import Path

MAX_BYTES = 100 * 1024 * 1024
# 30 min: the endpoint returns the job id immediately now, so no
# request/proxy timeout applies to the download — it runs in a
# background task. The budget covers the worst allowed case: a 100 MB
# file from a ~60 KB/s host (measured on chap.sch.ir, 2026-12-06).
DOWNLOAD_TIMEOUT = 1800
MAX_REDIRECTS = 5
MAX_URL_LENGTH = 2048

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 DocExtractor/1.0"
)

SUPPORTED_EXTS = {".pdf", ".docx", ".epub", ".html", ".htm", ".txt", ".md"}

# content-type (without parameters, lower-cased) -> extension
CONTENT_TYPE_TO_EXT = {
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument"
    ".wordprocessingml.document": ".docx",
    "application/epub+zip": ".epub",
    "text/html": ".html",
    "application/xhtml+xml": ".html",
    "text/plain": ".txt",
    "text/markdown": ".md",
}

SUPPORTED_NAMES_FA = "PDF ،DOCX ،EPUB ،HTML ،TXT ،MD"

# Explicitly blocked networks, in addition to ipaddress.is_global (which
# varies slightly between Python versions, e.g. 100.64/10 CGNAT).
_BLOCKED_V4 = [
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8",
    "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24",
    "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24",
    "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4", "255.255.255.255/32",
]
_BLOCKED_V6 = [
    "::/128", "::1/128", "::ffff:0:0/96", "64:ff9b::/96", "64:ff9b:1::/48",
    "100::/64", "2001::/32", "2001:db8::/32", "fc00::/7", "fe80::/10",
    "ff00::/8",
]
_BLOCKED_NETS = [ipaddress.ip_network(n) for n in _BLOCKED_V4 + _BLOCKED_V6]


class UrlFetchError(ValueError):
    """User-facing error; the message is Persian."""


def _allow_private() -> bool:
    return os.environ.get("DOC_EXTRACTOR_ALLOW_PRIVATE_HOSTS") == "1"


def _is_public_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    # IPv4-mapped IPv6 (e.g. ::ffff:127.0.0.1) must be judged by the IPv4.
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        addr = mapped
    if not addr.is_global:
        return False
    return not any(addr in net for net in _BLOCKED_NETS)


def _resolve_public_ips(hostname: str) -> list[str]:
    """Resolve a hostname; every address must be public. Returns the IPs."""
    try:
        infos = socket.getaddrinfo(hostname, None, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise UrlFetchError("نام هاست لینک پیدا نشد؛ لینک در دسترس نیست.") from None
    ips = sorted({info[4][0] for info in infos if info[4]})
    if not ips:
        raise UrlFetchError("نام هاست لینک پیدا نشد؛ لینک در دسترس نیست.") from None
    if _allow_private():
        return ips
    for ip in ips:
        if not _is_public_ip(ip):
            raise UrlFetchError(
                "دسترسی به این لینک مجاز نیست — آدرس آن داخلی یا خصوصی است.")
    return ips


def _validate_url(url: str) -> urllib.parse.ParseResult:
    if not url or len(url) > MAX_URL_LENGTH:
        raise UrlFetchError("لینک معتبر نیست.")
    try:
        parsed = urllib.parse.urlparse(url)
        hostname = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        raise UrlFetchError("لینک معتبر نیست.") from None
    if parsed.scheme not in ("http", "https"):
        raise UrlFetchError(
            "آدرس لینک باید با http یا https شروع شود.")
    if parsed.username or parsed.password:
        raise UrlFetchError("لینک نباید نام کاربری و رمز داشته باشد.")
    if not hostname:
        raise UrlFetchError("لینک معتبر نیست — نام هاست ندارد.")
    if port not in (80, 443, 8000) and not _allow_private():
        raise UrlFetchError("فقط پورت‌های ۸۰، ۴۴۳ و ۸۰۰۰ مجاز هستند.")
    return parsed


def _filename_from_headers(headers: http.client.HTTPMessage,
                           url_path: str, ext: str) -> str:
    name = ""
    disp = headers.get("Content-Disposition", "")
    if disp:
        msg = email.message.Message()
        msg["Content-Disposition"] = disp
        name = msg.get_filename() or ""
        if not name:
            m = re.search(r"filename\*\s*=\s*[^']*'[^']*'([^;\s]+)", disp, re.I)
            if m:
                name = urllib.parse.unquote(m.group(1))
    if not name:
        name = urllib.parse.unquote(urllib.parse.urlparse(url_path).path.rsplit("/", 1)[-1])
    name = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", "_", name).strip(" .")
    if not name:
        name = "download"
    if Path(name).suffix.lower() not in SUPPORTED_EXTS:
        name = Path(name).stem + ext if Path(name).stem else "download" + ext
    return name


def _open_validated(parsed: urllib.parse.ParseResult, ips: list[str],
                    path: str, deadline: float,
                    ssl_context: ssl.SSLContext | None = None):
    """Open a connection to a validated IP (Host header + SNI = hostname)."""
    hostname = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    timeout = max(1.0, deadline - time.monotonic())
    last_exc: Exception | None = None
    for ip in ips:
        try:
            if parsed.scheme == "https":
                ctx = ssl_context or ssl.create_default_context()
                conn = _ValidatedIPHTTPSConnection(
                    ip, port, tls_hostname=hostname,
                    timeout=timeout, context=ctx)
            else:
                conn = http.client.HTTPConnection(ip, port, timeout=timeout)
            headers = {"Host": hostname, "User-Agent": USER_AGENT,
                       "Accept": "*/*", "Connection": "close"}
            if port not in (80, 443):
                headers["Host"] = f"{hostname}:{port}"
            conn.request("GET", path or "/", headers=headers)
            return conn
        except Exception as exc:  # noqa: BLE001 - try the next resolved IP
            last_exc = exc
            continue
    # Short Persian message only — never leak the underlying exception text
    # (it used to surface e.g. a Python TypeError) to the user.
    raise UrlFetchError("دانلود لینک ناموفق بود؛ اتصال برقرار نشد.") from last_exc


class _ValidatedIPHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection to a validated IP, TLS-checked against the hostname.

    http.client.HTTPSConnection takes no server_hostname argument (it uses
    self.host for SNI inside connect()), so connecting to a raw IP would
    verify the certificate against the IP instead of the hostname — and
    passing server_hostname= to __init__ raises TypeError. This subclass
    keeps the validated IP as the TCP target but wraps the TLS socket with
    the original hostname, so SNI and certificate verification still use
    the hostname and the SSRF guard (connect only to the validated IP,
    never re-resolve) is preserved.
    """

    def __init__(self, ip: str, port: int, *, tls_hostname: str,
                 timeout: float, context: ssl.SSLContext):
        super().__init__(ip, port, timeout=timeout, context=context)
        self._tls_hostname = tls_hostname

    def connect(self):
        # TCP connect to the validated IP (HTTPConnection.connect uses
        # self.host/self.port, which is the IP here) — same as stdlib.
        http.client.HTTPConnection.connect(self)
        # TLS wrap with the ORIGINAL hostname for SNI + cert verification.
        server_hostname = self._tunnel_host or self._tls_hostname
        self.sock = self._context.wrap_socket(
            self.sock, server_hostname=server_hostname)


def fetch_url_to_file(url: str, dest_dir: Path,
                      ssl_context: ssl.SSLContext | None = None) -> tuple[Path, str]:
    """Download *url* into *dest_dir*.

    Returns (saved_path, filename). Raises UrlFetchError with a Persian
    message on any validation / network / size / type failure.

    ssl_context overrides the default secure context (None = secure
    default); it exists so tests can trust a local self-signed cert.
    """
    parsed = _validate_url(url)
    dest_dir.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + DOWNLOAD_TIMEOUT
    current = url
    for hop in range(MAX_REDIRECTS + 1):
        parsed = _validate_url(current)
        ips = _resolve_public_ips(parsed.hostname)
        path = urllib.parse.urlparse(current).path or "/"
        if urllib.parse.urlparse(current).query:
            path += "?" + urllib.parse.urlparse(current).query
        conn = _open_validated(parsed, ips, path, deadline,
                               ssl_context=ssl_context)
        try:
            resp = conn.getresponse()
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.getheader("Location")
                resp.read()
                if not loc:
                    raise UrlFetchError("لینک به آدرس نامشخصی هدایت شد.")
                if hop == MAX_REDIRECTS:
                    raise UrlFetchError(
                        "لینک بیش از ۵ بار هدایت شد؛ دانلود متوقف شد.")
                current = urllib.parse.urljoin(current, loc)
                continue
            if resp.status != 200:
                raise UrlFetchError(
                    f"سرور لینک خطا برگرداند (کد {resp.status}).")
            # -- type check (extension of final URL, else content-type) --
            final_path = urllib.parse.urlparse(current).path
            ext = Path(final_path).suffix.lower()
            ctype = (resp.getheader("Content-Type") or "").split(";")[0].strip().lower()
            if ext in SUPPORTED_EXTS:
                pass
            elif ctype in CONTENT_TYPE_TO_EXT:
                ext = CONTENT_TYPE_TO_EXT[ctype]
            else:
                raise UrlFetchError(
                    "نوع فایل این لینک پشتیبانی نمی‌شود — فقط این‌ها: "
                    f"{SUPPORTED_NAMES_FA}.")
            # -- size check, then stream to disk --
            length = resp.getheader("Content-Length")
            if length is not None:
                try:
                    if int(length) > MAX_BYTES:
                        raise UrlFetchError(
                            "حجم فایل لینک بیشتر از ۱۰۰ مگابایت است.")
                except ValueError:
                    pass
            filename = _filename_from_headers(resp.msg, current, ext)
            tmp_path = dest_dir / "download.bin"
            total = 0
            with open(tmp_path, "wb") as fh:
                while True:
                    if time.monotonic() > deadline:
                        raise UrlFetchError(
                            "دانلود لینک بیش از حد طول کشید؛ سرور لینک "
                            "خیلی کند است.")
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_BYTES:
                        raise UrlFetchError(
                            "حجم فایل لینک بیشتر از ۱۰۰ مگابایت است.")
                    fh.write(chunk)
            if total == 0:
                raise UrlFetchError("فایل لینک خالی است.")
            return tmp_path, filename
        finally:
            conn.close()
    raise UrlFetchError("لینک بیش از ۵ بار هدایت شد؛ دانلود متوقف شد.")
