"""Async HTTP layer: plain httpx, no headless browser, no paid scraping API.

Static HTTP is ~100x cheaper than rendering pages in a browser, and it is
enough for most marketing sites (WordPress, Webflow, Next.js SSR, HubSpot CMS...).
"""
from __future__ import annotations

import asyncio
import gzip
from dataclasses import dataclass, field

import httpx

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
MAX_BYTES = 2_000_000  # never download more than 2 MB per URL


@dataclass
class Page:
    url: str  # final URL after redirects
    status: int
    text: str = ""
    content_type: str = ""
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and 200 <= self.status < 300


@dataclass
class FetchStats:
    requests: int = 0
    bytes: int = 0
    errors: int = 0
    by_kind: dict[str, int] = field(default_factory=dict)


class Fetcher:
    def __init__(self, concurrency: int = 64, timeout: float = 15.0):
        self.sem = asyncio.Semaphore(concurrency)
        self.client = httpx.AsyncClient(
            http2=True,
            follow_redirects=True,
            max_redirects=8,
            timeout=httpx.Timeout(timeout, connect=8.0),
            headers={
                "User-Agent": UA,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
            limits=httpx.Limits(max_connections=concurrency * 2, max_keepalive_connections=concurrency),
        )
        self.stats = FetchStats()

    async def close(self) -> None:
        await self.client.aclose()

    async def get(self, url: str, kind: str = "page") -> Page:
        async with self.sem:
            self.stats.requests += 1
            self.stats.by_kind[kind] = self.stats.by_kind.get(kind, 0) + 1
            try:
                async with self.client.stream("GET", url) as r:
                    ctype = r.headers.get("content-type", "")
                    buf = bytearray()
                    async for chunk in r.aiter_bytes():
                        buf.extend(chunk)
                        if len(buf) > MAX_BYTES:
                            break
                    self.stats.bytes += len(buf)
                    raw = bytes(buf)
                    if raw[:2] == b"\x1f\x8b":  # .xml.gz sitemaps
                        try:
                            raw = gzip.decompress(raw)
                        except Exception:
                            pass
                    text = raw.decode(r.encoding or "utf-8", errors="replace")
                    return Page(url=str(r.url), status=r.status_code, text=text, content_type=ctype)
            except Exception as e:  # DNS, TLS, timeouts, protocol errors
                self.stats.errors += 1
                return Page(url=url, status=0, error=f"{type(e).__name__}: {e}"[:200])

    async def get_homepage(self, domain: str) -> Page:
        """Try https://domain, https://www.domain, then http://domain."""
        last: Page | None = None
        for url in (f"https://{domain}/", f"https://www.{domain}/", f"http://{domain}/"):
            if domain.startswith("www.") and "://www.www." in url:
                continue
            p = await self.get(url, kind="homepage")
            if p.ok and "html" in (p.content_type or "html"):
                return p
            last = p
            # A real HTTP answer (403/404/500) means the host exists: don't burn more requests.
            if p.status and p.status not in (0,):
                if p.status in (403, 429, 503):
                    break
        assert last is not None
        return last
