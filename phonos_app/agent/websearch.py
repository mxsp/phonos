"""Optional public-web tools (search + one page), with explicit guard rails.

The assistant's facts about Phonos always come from Phonos.  These tools exist
for external context only: current documentation, model cards, public papers.
``fetch_url`` refuses local, private, link-local, shared (CGNAT) and
credential-bearing URLs and checks every redirect, so the assistant cannot be
used as an SSRF probe.  Without an outbound proxy the connection goes to the
very address that was checked (no second DNS lookup), which closes the DNS
rebinding gap.  Pages are reduced to their main content (``<main>``/``<article>``,
without navigation, headers and footers); PDFs are read as text when ``pypdf``
is installed.
"""

from __future__ import annotations

import html
import http.client
import ipaddress
import json
import re
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request

MAX_BYTES = 10 * 1024 * 1024
MAX_REDIRECTS = 3
USER_AGENT = "phonos-agent/1.0 (+https://phonos.fyreflysystems.de)"


class WebError(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)
_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")


def is_public_ip(address: str) -> bool:
    """True only for globally routable unicast addresses (IPv4-mapped IPv6 unwrapped)."""
    try:
        ip = ipaddress.ip_address(str(address).split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip.sixtofour is not None:
            ip = ip.sixtofour
        elif ip.teredo is not None:
            return False
    if ip.is_multicast or ip.is_loopback or ip.is_link_local or ip.is_private or ip.is_reserved \
            or ip.is_unspecified:
        return False
    return bool(ip.is_global)


def resolve_public(host: str, port: int) -> str:
    """Resolve ``host`` and return one address, refusing if *any* address is not public."""
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise WebError(f"Host not found: {host}") from exc
    addresses = [info[4][0] for info in infos]
    if not addresses:
        raise WebError(f"Host not found: {host}")
    for address in addresses:
        if not is_public_ip(address):
            raise WebError("Local and private addresses are blocked.")
    return addresses[0]


def _check_public_url(url: str) -> str:
    url = (url or "").strip()
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise WebError("Only http:// and https:// URLs are allowed.")
    if parsed.username or parsed.password:
        raise WebError("URLs with credentials are not allowed.")
    host = parsed.hostname
    if not host:
        raise WebError("The URL has no host.")
    resolve_public(host, parsed.port or (443 if parsed.scheme == "https" else 80))
    if parsed.port and parsed.port not in (80, 443, 8080, 8443):
        # Keep the rule narrow; SearXNG instances on another port can still be
        # used through the search setting, not through arbitrary fetch_url.
        raise WebError("Only the usual web ports are allowed.")
    return url


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """Connects to an address checked beforehand instead of resolving the host again."""

    def __init__(self, host, *, pinned: str, **kwargs):
        super().__init__(host, **kwargs)
        self._pinned = pinned

    def connect(self):
        self.sock = socket.create_connection((self._pinned, self.port), self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, *, pinned: str, **kwargs):
        super().__init__(host, context=ssl.create_default_context(), **kwargs)
        self._pinned = pinned

    def connect(self):
        sock = socket.create_connection((self._pinned, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def _uses_proxy(scheme: str) -> bool:
    return bool(urllib.request.getproxies().get(scheme))


def _pinned_get(url: str, headers: dict) -> tuple[int, dict, bytes]:
    """GET without a second DNS lookup: ``(status, headers, body)``; redirects are returned, not followed."""
    parsed = urllib.parse.urlparse(url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    address = resolve_public(parsed.hostname or "", port)
    cls = _PinnedHTTPSConnection if parsed.scheme == "https" else _PinnedHTTPConnection
    conn = cls(parsed.hostname, port=port, timeout=20, pinned=address)
    try:
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        conn.request("GET", path, headers={**headers, "Accept-Encoding": "identity"})
        response = conn.getresponse()
        body = response.read(MAX_BYTES + 1)
        return response.status, {k.lower(): v for k, v in response.getheaders()}, body
    finally:
        conn.close()


def _decode(body: bytes, content_type: str) -> str:
    charset = "utf-8"
    match = re.search(r"charset=([A-Za-z0-9._-]+)", content_type or "")
    if match:
        charset = match.group(1)
    try:
        return body.decode(charset, "replace")
    except LookupError:
        return body.decode("utf-8", "replace")


def _open_bytes(url: str, *, accept: str) -> tuple[bytes, str, str]:
    """Fetch a public URL following checked redirects: ``(body, content_type_header, final_url)``."""
    current = _check_public_url(url)
    headers = {"User-Agent": USER_AGENT, "Accept": accept, "Accept-Language": "en,de;q=0.8"}
    for _ in range(MAX_REDIRECTS + 1):
        scheme = urllib.parse.urlparse(current).scheme
        if _uses_proxy(scheme):
            # Behind an outbound proxy the proxy resolves the host; keep urllib's proxy support.
            request = urllib.request.Request(current, headers=headers)
            try:
                with _OPENER.open(request, timeout=20) as response:
                    status, rheaders = 200, {k.lower(): v for k, v in response.headers.items()}
                    body = response.read(MAX_BYTES + 1)
            except urllib.error.HTTPError as exc:
                status, rheaders, body = exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, b""
            except Exception as exc:  # noqa: BLE001
                raise WebError(f"Could not fetch the page: {exc}") from exc
        else:
            try:
                status, rheaders, body = _pinned_get(current, headers)
            except WebError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise WebError(f"Could not fetch the page: {exc}") from exc
        if status in (301, 302, 303, 307, 308):
            location = rheaders.get("location")
            if not location:
                raise WebError(f"Redirect {status} without a target.")
            current = _check_public_url(urllib.parse.urljoin(current, location))
            continue
        if status >= 400:
            raise WebError(f"The server answered with HTTP {status}.")
        if len(body) > MAX_BYTES:
            raise WebError("The page is larger than 10 MB.")
        return body, rheaders.get("content-type") or "", current
    raise WebError("Too many redirects.")


def _open(url: str, *, accept: str = "text/html,application/xhtml+xml,text/plain") -> tuple[str, str]:
    body, content_type, _final = _open_bytes(url, accept=accept)
    return _decode(body, content_type), content_type.split(";")[0].strip().lower()


def _main_content(page: str) -> str:
    """The page's main content: <main> or the largest <article>, without nav/header/footer/aside."""
    page = re.sub(r"(?is)<(script|style|noscript|svg|template|iframe)[^>]*>.*?</\1>", " ", page)
    for pattern in (r"(?is)<main[^>]*>(.*?)</main>", r"(?is)<article[^>]*>(.*?)</article>",
                    r'(?is)<div[^>]+(?:id|class)="[^"]*\b(?:content|main-content|article-body)\b[^"]*"[^>]*>(.*)'):
        blocks = re.findall(pattern, page)
        if blocks:
            best = max(blocks, key=len)
            if len(_TAG.sub(" ", best).split()) >= 60:
                page = best
                break
    return re.sub(r"(?is)<(nav|header|footer|aside|form)[^>]*>.*?</\1>", " ", page)


def _title(page: str) -> str:
    match = re.search(r"(?is)<title[^>]*>(.*?)</title>", page or "")
    return _WS.sub(" ", html.unescape(_TAG.sub(" ", match.group(1)))).strip()[:300] if match else ""


def pdf_text(data: bytes, max_pages: int = 40) -> str:
    try:
        import io

        from pypdf import PdfReader
    except ImportError as exc:
        raise WebError("This is a PDF and the PDF reader (pypdf) is not installed on this server.") from exc
    try:
        reader = PdfReader(io.BytesIO(data))
        parts = []
        for index, page in enumerate(reader.pages[:max_pages]):
            parts.append(f"[page {index + 1}]\n" + (page.extract_text() or ""))
        return "\n".join(parts)
    except Exception as exc:  # noqa: BLE001
        raise WebError(f"The PDF could not be read: {exc}") from exc


def _plain(text: str) -> str:
    text = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", text)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(p|div|li|h[1-6]|tr)>", "\n", text)
    text = _TAG.sub(" ", text)
    text = html.unescape(text)
    lines = [_WS.sub(" ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def search(query: str, limit: int = 6) -> dict:
    """DuckDuckGo HTML search without an API key."""
    query = (query or "").strip()[:400]
    if not query:
        raise WebError("The query is empty.")
    limit = max(1, min(int(limit or 6), 12))
    url = "https://html.duckduckgo.com/html/?" + urllib.parse.urlencode({"q": query})
    page, _ = _open(url, accept="text/html")
    results = []
    # DDG's HTML result blocks are stable enough for a small reader; links can
    # be protocol-relative or wrapped in /l/?uddg=.
    pattern = re.compile(
        r'(?is)<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>'
        r'.*?<a[^>]+class="result__snippet"[^>]*>(.*?)</a>'
    )
    for match in pattern.finditer(page):
        href = html.unescape(match.group(1))
        title = _plain(match.group(2))[:200]
        snippet = _plain(match.group(3))[:400]
        if href.startswith("//"):
            href = "https:" + href
        parsed = urllib.parse.urlparse(href)
        if parsed.path.startswith("/l/"):
            target = urllib.parse.parse_qs(parsed.query).get("uddg")
            if target:
                href = target[0]
        if not href.startswith(("http://", "https://")):
            continue
        results.append({"title": title, "url": href, "snippet": snippet})
        if len(results) >= limit:
            break
    if not results:
        # Fall back to the lite endpoint's simpler markup.
        lite_url = "https://lite.duckduckgo.com/lite/?" + urllib.parse.urlencode({"q": query})
        lite, _ = _open(lite_url, accept="text/html")
        for match in re.finditer(r'(?is)<a[^>]+href="(https?://[^"]+)"[^>]*>(.*?)</a>', lite):
            href = html.unescape(match.group(1))
            title = _plain(match.group(2))[:200]
            if title and len(title) > 3:
                results.append({"title": title, "url": href, "snippet": ""})
            if len(results) >= limit:
                break
    if not results:
        raise WebError("No results were found.")
    return {"query": query, "results": results, "source": "DuckDuckGo"}


def fetch(url: str, max_chars: int = 6000, *, offset: int = 0, full_page: bool = False) -> dict:
    """Read a public page as text: main content by default, ``full_page`` for everything.

    ``offset`` continues a long page where an earlier call stopped.
    """
    max_chars = max(500, min(int(max_chars or 6000), 20000))
    offset = max(0, int(offset or 0))
    body, content_type, final_url = _open_bytes(
        url, accept="text/html,application/xhtml+xml,text/plain,application/pdf;q=0.9,*/*;q=0.5")
    ctype = content_type.split(";")[0].strip().lower()
    title = ""
    if ctype == "application/pdf" or body[:5] == b"%PDF-":
        text = pdf_text(body)
        ctype = "application/pdf"
    elif ctype and not (ctype.startswith("text/") or "html" in ctype or "xml" in ctype or "json" in ctype):
        raise WebError(f"This content type cannot be read as text ({ctype}).")
    else:
        page = _decode(body, content_type)
        title = _title(page)
        text = _plain(page if full_page or "html" not in ctype else _main_content(page))
    chunk = text[offset:offset + max_chars]
    out = {
        "url": url,
        "content_type": ctype,
        "text": chunk,
        "chars": len(text),
        "truncated": offset + max_chars < len(text),
    }
    if title:
        out["title"] = title
    if final_url != url:
        out["final_url"] = final_url
    if out["truncated"]:
        out["next_offset"] = offset + max_chars
    return out


def json_summary(value) -> str:
    return json.dumps(value, ensure_ascii=False)[:2000]
