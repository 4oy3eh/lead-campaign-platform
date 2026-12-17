"""
Shared raw-HTML fetcher with 3-pass WAF fallback.

Pass 1: minimal headers (fast, works for most sites).
Pass 2: full browser-like headers to bypass simple WAFs (on 403/406/421/503).
Pass 3: curl_cffi with Chrome TLS fingerprint impersonation (same WAF
        statuses, and only when the optional ``curl_cffi`` package is
        installed — ``pip install curl_cffi``). Defeats WAFs that fingerprint
        the TLS handshake (Cloudflare etc.) where plain ``requests`` always
        fails regardless of headers.

Public API:
  fetch_with_diagnostics(url, timeout) -> FetchResult | FetchFailure
      Returns HTML + final URL on success, or a structured failure reason
      (kind, HTTP status, detail) instead of a bare ``None``.
  fetch_with_redirect_info(url, timeout) -> FetchResult | None
      Returns both HTML and the final URL after all redirects.
  fetch_raw_html(url, timeout) -> str | None
      Thin wrapper — returns only the HTML (backward-compatible).
"""

import logging
import re
import threading
import time
from dataclasses import dataclass

import requests
import urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

logger = logging.getLogger(__name__)

# Hard cap per response body. Real homepages are <1 MB; anything bigger is a
# misconfigured endpoint streaming a file. Without this cap a single huge
# response blows memory: requests buffers the full body, then response.text
# runs chardet over it (regex over the whole buffer → MemoryError observed
# in production with parallel scraping).
_MAX_HTML_BYTES = 5 * 1024 * 1024

# Content types worth parsing — everything else (pdf, zip, video, images,
# octet-stream …) is skipped before downloading the body.
_TEXT_CONTENT_TYPES = (
    "text/html", "application/xhtml", "text/plain", "application/xml", "text/xml",
)

_CHARSET_RE = re.compile(rb'charset=["\']?([a-zA-Z0-9_\-]+)')


def _read_limited_text(response, deadline: float | None = None) -> str | None:
    """Stream the body up to ``_MAX_HTML_BYTES`` and decode it without chardet.

    chardet (requests' ``apparent_encoding``) is avoided deliberately — it is
    extremely CPU/memory hungry on large buffers. Encoding is taken from the
    Content-Type header, then sniffed from the first 2 KB (``<meta charset>``),
    then falls back to UTF-8 with replacement characters.

    Args:
        response: A streamed requests Response (``stream=True``).
        deadline: Optional ``time.monotonic()`` wall-clock cutoff for the whole
            body download. With ``stream=True`` the socket ``timeout`` only
            bounds the gap BETWEEN chunks, not the total — a slow-loris server
            that trickles a few bytes per read keeps a worker thread hung
            indefinitely (observed: night-batch scrape frozen for hours with
            every pool thread stuck mid-download). This hard cap aborts such
            reads; whatever was received so far is used (usually empty/tiny →
            treated as a failure upstream).

    Returns:
        Decoded text (possibly truncated at the cap), or None for non-text
        content types or an empty body.
    """
    ctype = (response.headers.get("Content-Type") or "").lower()
    if ctype and not any(t in ctype for t in _TEXT_CONTENT_TYPES):
        logger.info(
            f"Skipping non-HTML content ({ctype.split(';')[0]}) from {response.url}"
        )
        response.close()
        return None

    buf = bytearray()
    try:
        for chunk in response.iter_content(chunk_size=65536):
            buf.extend(chunk)
            if len(buf) >= _MAX_HTML_BYTES:
                logger.warning(
                    f"Response from {response.url} exceeds "
                    f"{_MAX_HTML_BYTES // 1_048_576} MB — truncated"
                )
                break
            if deadline is not None and time.monotonic() > deadline:
                logger.warning(
                    f"Body download from {response.url} exceeded its time budget "
                    f"({len(buf)} bytes read) — aborting slow/stalled transfer"
                )
                break
    finally:
        response.close()

    if not buf:
        return None

    return _decode_body(bytes(buf), ctype)


def _decode_body(data: bytes, content_type: str) -> str:
    """Decode a response body, trusting the header charset only if it exists.

    ``requests`` never leaves ``response.encoding`` empty for a textual
    response: with no charset in the Content-Type it falls back to
    ISO-8859-1, the HTTP/1.1 default. Reading that attribute directly
    therefore meant the ``<meta charset>`` declared by the page was never
    consulted, and the many German sites that serve UTF-8 under a bare
    ``Content-Type: text/html`` came out as mojibake — every umlaut turned
    into two characters, through to the scraped company name and address.
    Measured on a random sample of 45 live sites: 3 were affected.

    Args:
        data: Raw response bytes, already size-capped.
        content_type: Lowercased Content-Type header, "" when absent.

    Returns:
        Decoded text. Undecodable bytes are replaced rather than raising —
        a partially readable page beats no page.
    """
    encoding = ""
    if "charset=" in content_type:
        declared = content_type.split("charset=", 1)[1].split(";")[0].strip()
        encoding = declared.strip("\"'")
    if not encoding:
        match = _CHARSET_RE.search(data[:2048].lower())
        encoding = match.group(1).decode("ascii", "ignore") if match else "utf-8"
    try:
        return data.decode(encoding, errors="replace")
    except LookupError:
        logger.info(f"Unknown charset {encoding!r}; decoding as UTF-8")
        return data.decode("utf-8", errors="replace")

# One Session per thread: connection pooling (keep-alive) avoids a fresh
# TCP+TLS handshake per request. Sessions are not thread-safe, hence
# thread-local storage — enrichment workers fetch from pool threads.
_thread_local = threading.local()


def _get_session() -> requests.Session:
    """Return the calling thread's reusable :class:`requests.Session`."""
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        _thread_local.session = session
    return session

_MINIMAL_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
}

_BROWSER_HEADERS = {
    'User-Agent': (
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
        'AppleWebKit/537.36 (KHTML, like Gecko) '
        'Chrome/120.0.0.0 Safari/537.36'
    ),
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
    'Accept-Language': 'de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7',
    'Accept-Encoding': 'gzip, deflate, br',
    'Connection': 'keep-alive',
    'Upgrade-Insecure-Requests': '1',
    'Sec-Fetch-Dest': 'document',
    'Sec-Fetch-Mode': 'navigate',
    'Sec-Fetch-Site': 'none',
    'Sec-Fetch-User': '?1',
    'Cache-Control': 'max-age=0',
}


@dataclass(frozen=True)
class FetchResult:
    """Result of a single HTTP fetch.

    Attributes:
        html: Raw HTML response body.
        final_url: URL after all redirects (may differ from the requested URL).
    """

    html: str
    final_url: str


@dataclass(frozen=True)
class FetchFailure:
    """Structured reason for a failed fetch.

    Attributes:
        kind: Failure category — one of ``'http'`` (non-2xx status),
            ``'blocked'`` (WAF/bot protection survived all bypass passes),
            ``'timeout'``, ``'connection'`` (DNS/refused/reset),
            ``'ssl'``, ``'empty_body'`` (2xx but no usable text), or
            ``'error'`` (any other request failure).
        http_status: HTTP status code when known, else 0.
        detail: Short human-readable explanation (includes the URL).
    """

    kind: str
    http_status: int = 0
    detail: str = ""


def fetch_with_diagnostics(url: str, timeout: int = 20) -> FetchResult | FetchFailure:
    """Fetch *url* and return either the content or a structured failure.

    Same fetching strategy as :func:`fetch_with_redirect_info` (scheme
    fallback, 3-pass WAF bypass), but failures come back as
    :class:`FetchFailure` instead of ``None`` so callers can persist WHY the
    fetch failed (HTTP status, timeout, DNS …).

    Args:
        url: Target URL. ``https://`` is prepended when the scheme is absent.
        timeout: Per-attempt request timeout in seconds.

    Returns:
        :class:`FetchResult` on success, :class:`FetchFailure` on failure.
    """
    if url.startswith(('http://', 'https://')):
        return _fetch_one_scheme(url, timeout)

    result = _fetch_one_scheme('https://' + url, timeout)
    if isinstance(result, FetchFailure):
        logger.info(f"HTTPS failed for {url}, falling back to http://")
        http_result = _fetch_one_scheme('http://' + url, timeout)
        if isinstance(http_result, FetchResult):
            return http_result
        # Both schemes failed — prefer the failure that carries an HTTP
        # status (more actionable than a bare connection error).
        return http_result if http_result.http_status and not result.http_status else result
    return result


def fetch_with_redirect_info(url: str, timeout: int = 20) -> FetchResult | None:
    """Fetch *url* and return HTML together with the post-redirect final URL.

    Two-pass strategy:
      1. Minimal headers — fast, works for the majority of sites.
      2. Browser headers — retried only when pass 1 returns HTTP 403 (WAF block).

    Scheme fallback: when *url* has no scheme, ``https://`` is tried first and
    ``http://`` is retried on failure (some legacy SMB sites are HTTP-only).
    An explicitly given scheme is respected — no fallback.

    SSL verification is intentionally disabled (verify=False) because a significant
    portion of German SMB websites have expired, self-signed, or misconfigured TLS
    certificates. This fetcher only reads publicly visible HTML — no sensitive data
    is transmitted — so certificate validity is not a security concern here.
    urllib3 InsecureRequestWarning is suppressed at module level for the same reason.

    Args:
        url: Target URL. ``https://`` is prepended when the scheme is absent.
        timeout: Per-attempt request timeout in seconds.

    Returns:
        :class:`FetchResult` on success, ``None`` on any failure.
    """
    result = fetch_with_diagnostics(url, timeout)
    return result if isinstance(result, FetchResult) else None


# Statuses that typically come from a WAF/bot blocker rather than the site
# itself — worth retrying with full browser headers and TLS impersonation.
# (Cloudflare uses 403 and 503; some WAFs answer 406 or 421 to non-browsers.)
_WAF_STATUSES = frozenset({403, 406, 421, 503})


def _fetch_one_scheme(url: str, timeout: int) -> FetchResult | FetchFailure:
    """Fetch *url* (scheme already present): 2-pass headers + TLS-impersonation."""
    for attempt, headers in enumerate((_MINIMAL_HEADERS, _BROWSER_HEADERS), 1):
        try:
            # stream=True: status/headers arrive first, the body is read
            # explicitly via _read_limited_text with a hard size cap.
            response = _get_session().get(
                url,
                headers=headers,
                timeout=timeout,
                verify=False,
                allow_redirects=True,
                stream=True,
            )
            if response.status_code in _WAF_STATUSES and attempt == 1:
                response.close()
                logger.info(
                    f"Got {response.status_code} for {url}, "
                    f"retrying with browser headers…"
                )
                continue
            if response.status_code in _WAF_STATUSES:
                waf_status = response.status_code
                response.close()
                impersonated = _fetch_impersonated(url, timeout)
                if impersonated is not None:
                    return impersonated
                return FetchFailure(
                    kind='blocked',
                    http_status=waf_status,
                    detail=f"HTTP {waf_status} (WAF/bot protection) {url}",
                )
            response.raise_for_status()
            final_url = response.url
            # Headers have arrived; give the body its own wall-clock budget so a
            # trickle-feeding server cannot pin this thread past ``timeout``.
            text = _read_limited_text(response, deadline=time.monotonic() + timeout)
            if not text:
                # Empty/non-text body is useless downstream — treat as failure
                # so the pipeline does not spend Gemini calls on nothing.
                logger.warning(f"Empty or non-text response body from {final_url}")
                return FetchFailure(
                    kind='empty_body',
                    detail=f"empty or non-text response body {final_url}",
                )
            logger.debug(f"Fetched {len(text)} chars from {final_url}")
            return FetchResult(html=text, final_url=final_url)

        except requests.exceptions.HTTPError as e:
            code = e.response.status_code if e.response is not None else 0
            if code in _WAF_STATUSES and attempt == 1:
                logger.info(f"Got {code} for {url}, retrying with browser headers…")
                continue
            if code in _WAF_STATUSES:
                impersonated = _fetch_impersonated(url, timeout)
                if impersonated is not None:
                    return impersonated
                return FetchFailure(
                    kind='blocked',
                    http_status=code,
                    detail=f"HTTP {code} (WAF/bot protection) {url}",
                )
            logger.warning(f"HTTP {code} fetching {url}: {e}")
            return FetchFailure(
                kind='http', http_status=code, detail=f"HTTP {code} {url}"
            )

        # Timeout MUST be caught before ConnectionError: requests'
        # ConnectTimeout subclasses both, and it belongs in 'timeout'.
        except requests.exceptions.Timeout:
            logger.warning(f"Timeout ({timeout}s) fetching {url}")
            return FetchFailure(
                kind='timeout', detail=f"timeout after {timeout}s {url}"
            )

        except requests.exceptions.SSLError as e:
            logger.warning(f"SSL error fetching {url}: {e}")
            return FetchFailure(kind='ssl', detail=f"SSL error {url}")

        except requests.exceptions.ConnectionError as e:
            logger.warning(f"Connection error fetching {url}: {e}")
            return FetchFailure(
                kind='connection', detail=f"connection failed (DNS/refused) {url}"
            )

        except requests.exceptions.RequestException as e:
            logger.warning(f"Request error fetching {url}: {e}")
            return FetchFailure(
                kind='error', detail=f"{type(e).__name__} {url}"
            )

    logger.warning(f"All fetch attempts failed for {url}")
    return FetchFailure(kind='error', detail=f"all fetch attempts failed {url}")


def _fetch_impersonated(url: str, timeout: int) -> FetchResult | None:
    """Last-resort fetch with Chrome TLS fingerprint via optional curl_cffi.

    WAFs like Cloudflare fingerprint the TLS handshake itself — header changes
    alone never get past them with plain ``requests``. curl_cffi impersonates
    a real Chrome client at the TLS level. No-op (returns None) when the
    package is not installed.
    """
    try:
        from curl_cffi import requests as curl_requests
    except ImportError:
        logger.info(
            f"403 persists for {url} — install curl_cffi "
            f"(pip install curl_cffi) to enable TLS impersonation fallback"
        )
        return None

    try:
        response = curl_requests.get(
            url,
            impersonate="chrome",
            timeout=timeout,
            verify=False,
            allow_redirects=True,
        )
        if response.status_code == 200 and response.content:
            if len(response.content) > _MAX_HTML_BYTES:
                logger.warning(
                    f"TLS impersonation response from {url} exceeds cap — truncated"
                )
            # Same charset rule as the requests path: curl_cffi mirrors the
            # requests API, so its .encoding carries the ISO-8859-1 default
            # too and must not be trusted over the page's own declaration.
            text = _decode_body(
                response.content[:_MAX_HTML_BYTES],
                (response.headers.get("Content-Type") or "").lower(),
            )
            logger.info(f"TLS impersonation succeeded for {url}")
            return FetchResult(html=text, final_url=str(response.url))
        logger.warning(
            f"TLS impersonation got HTTP {response.status_code} for {url}"
        )
    except Exception as e:
        logger.warning(f"TLS impersonation failed for {url}: {e}")
    return None


def fetch_raw_html(url: str, timeout: int = 20) -> str | None:
    """Fetch *url* and return raw HTML, or ``None`` on failure.

    Backward-compatible wrapper around :func:`fetch_with_redirect_info`.
    Use :func:`fetch_with_redirect_info` directly when the final URL is needed.
    """
    result = fetch_with_redirect_info(url, timeout)
    return result.html if result else None