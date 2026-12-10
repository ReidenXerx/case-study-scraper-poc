"""Common Crawl fallback for domains we cannot fetch live (bot-blocked, rate-limited, down).

Common Crawl is a free public web archive. Its crawler (CCBot) honours robots.txt, so if a
site blocks CCBot too, the archive simply holds no usable (HTTP 200) captures and we report
the domain as blocked: this is not a way around a site's choice to keep bots out.

Flow per domain:
  1. CDX index API (last N monthly crawls) -> list of captured URLs (works like a sitemap)
  2. keep only HTTP 200 HTML captures, newest per URL
  3. pages are read with an HTTP Range request from the public WARC files on data.commoncrawl.org

For production volumes use the columnar index (Parquet on S3, via Athena/DuckDB) instead of
the public CDX API, which is rate-limited and sometimes answers 503/504.
"""
from __future__ import annotations

import asyncio
import gzip
import json
import re
import zlib
from urllib.parse import urlsplit

import httpx

from .fetch import FetchStats, Page

CC_UA = "casestudy-poc/0.1 (research prototype; uses Common Crawl public data)"
COLLINFO = "https://index.commoncrawl.org/collinfo.json"
DATA = "https://data.commoncrawl.org/"


def key(url: str) -> str:
    u = urlsplit(url)
    return (u.hostname or "").lower().removeprefix("www.") + (u.path.rstrip("/") or "")


class CommonCrawl:
    def __init__(self, n_indexes: int = 4, concurrency: int = 2):
        self.n_indexes = n_indexes
        self.sem = asyncio.Semaphore(concurrency)  # the public index is a shared, fragile resource
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(60, connect=10), headers={"User-Agent": CC_UA},
                                        follow_redirects=True)
        self._indexes: list[str] | None = None
        self._lock = asyncio.Lock()
        self.stats = FetchStats()

    async def close(self) -> None:
        await self.client.aclose()

    async def _get(self, url: str, headers: dict | None = None, kind: str = "cc") -> httpx.Response | None:
        for attempt in range(4):
            async with self.sem:
                self.stats.requests += 1
                self.stats.by_kind[kind] = self.stats.by_kind.get(kind, 0) + 1
                try:
                    r = await self.client.get(url, headers=headers)
                    self.stats.bytes += len(r.content)
                    if r.status_code < 500 and r.status_code != 429:
                        return r
                except httpx.HTTPError:
                    pass
            self.stats.errors += 1
            await asyncio.sleep(2 * 2 ** attempt)  # 2, 4, 8, 16 s
        return None

    async def indexes(self) -> list[str]:
        async with self._lock:  # many domains ask at once; fetch the crawl list once
            if self._indexes is None:
                r = await self._get(COLLINFO, kind="cc_collinfo")
                ok = r is not None and r.status_code == 200
                self._indexes = [c["cdx-api"] for c in r.json()[: self.n_indexes]] if ok else []
        return self._indexes

    async def captures(self, domain: str) -> dict[str, dict]:
        """normalized url -> newest HTTP-200 HTML capture record."""
        best: dict[str, dict] = {}
        blocked_too = answered = 0
        for api in await self.indexes():
            q = (f"{api}?url={domain}&matchType=domain&output=json"
                 f"&fl=url,timestamp,status,mime,filename,offset,length&limit=5000")
            r = await self._get(q, kind="cc_index")
            if r is None:
                continue  # index unavailable after retries
            answered += 1
            if r.status_code != 200:
                continue  # 404 = no captures in this crawl
            for line in r.text.splitlines():
                if not line.startswith("{"):
                    continue
                rec = json.loads(line)
                if "url" not in rec:
                    continue
                if rec.get("status") != "200":
                    blocked_too += rec.get("status") in ("403", "429", "503")
                    continue
                if "html" not in (rec.get("mime") or ""):
                    continue
                k = key(rec["url"])
                if k not in best or rec["timestamp"] > best[k]["timestamp"]:
                    best[k] = rec
        if not best and blocked_too:
            best["__blocked__"] = {"count": blocked_too}
        elif not best and not answered:
            best["__error__"] = {}
        return best

    async def fetch(self, rec: dict) -> str | None:
        start = int(rec["offset"])
        end = start + int(rec["length"]) - 1
        r = await self._get(DATA + rec["filename"], headers={"Range": f"bytes={start}-{end}"}, kind="cc_warc")
        if r is None or r.status_code not in (200, 206):
            return None
        try:
            raw = gzip.decompress(r.content)
        except OSError:
            return None
        parts = raw.split(b"\r\n\r\n", 2)  # WARC headers / HTTP headers / body
        if len(parts) < 3:
            return None
        http_headers, body = parts[1].decode("latin-1").lower(), parts[2]
        if "content-encoding: gzip" in http_headers:
            try:
                body = zlib.decompress(body, 16 + zlib.MAX_WBITS)
            except zlib.error:
                pass
        m = re.search(r"charset=([\w-]+)", http_headers)
        return body.decode(m.group(1) if m else "utf-8", errors="replace")


class ArchiveSource:
    """Fetcher-compatible view of one domain's Common Crawl captures."""

    def __init__(self, cc: CommonCrawl, caps: dict[str, dict]):
        self.cc, self.caps = cc, caps

    @property
    def urls(self) -> list[str]:
        return [r["url"] for r in self.caps.values()]

    @property
    def newest(self) -> str:
        ts = max(r["timestamp"] for r in self.caps.values())
        return f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}"

    async def get(self, url: str, kind: str = "page") -> Page:
        rec = self.caps.get(key(url))
        if rec is None:
            return Page(url=url, status=404, error="not in archive")
        html = await self.cc.fetch(rec)
        if html is None:
            return Page(url=url, status=0, error="archive fetch failed")
        return Page(url=rec["url"], status=200, text=html, content_type="text/html")

    async def get_homepage(self, domain: str) -> Page:
        for k in (domain, "www." + domain):
            if k.removeprefix("www.") in self.caps:
                return await self.get("https://" + k + "/", kind="homepage")
        return Page(url=f"https://{domain}/", status=404, error="homepage not in archive")
