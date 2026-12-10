"""Optional headless-browser fallback, used ONLY for pages that come back empty over plain HTTP
(client-side rendered sites: React/Framer/Wix SPAs). Typically a small share of domains,
so the browser cost stays off the main path.

Uses the locally installed Chrome (channel="chrome") so no browser download is needed;
on a server, `playwright install chromium` and pass channel=None.

Note: this is NOT a bot-protection bypass. Sites that answer 403/429 (e.g. Cloudflare blocks)
are reported as `blocked` and never sent to the browser.
"""
from __future__ import annotations

import asyncio

from .fetch import FetchStats, Page

BLOCK_TYPES = {"image", "media", "font", "stylesheet"}  # save bandwidth & time


class Renderer:
    def __init__(self, concurrency: int = 4, channel: str | None = "chrome", timeout_ms: int = 20000):
        self.sem = asyncio.Semaphore(concurrency)
        self.channel = channel
        self.timeout_ms = timeout_ms
        self.stats = FetchStats()
        self._pw = self._browser = self._ctx = None

    async def start(self) -> "Renderer":
        from playwright.async_api import async_playwright

        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(channel=self.channel, headless=True)
        self._ctx = await self._browser.new_context()

        async def _route(route):
            if route.request.resource_type in BLOCK_TYPES:
                await route.abort()
            else:
                await route.continue_()

        await self._ctx.route("**/*", _route)
        return self

    async def close(self) -> None:
        for obj in (self._ctx, self._browser):
            if obj:
                await obj.close()
        if self._pw:
            await self._pw.stop()

    async def get(self, url: str, kind: str = "render") -> Page:
        async with self.sem:
            self.stats.requests += 1
            self.stats.by_kind[kind] = self.stats.by_kind.get(kind, 0) + 1
            pg = await self._ctx.new_page()
            try:
                r = await pg.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
                try:
                    await pg.wait_for_load_state("networkidle", timeout=4000)
                except Exception:
                    pass
                html = await pg.content()
                self.stats.bytes += len(html)
                return Page(url=pg.url, status=r.status if r else 0, text=html, content_type="text/html")
            except Exception as e:
                self.stats.errors += 1
                return Page(url=url, status=0, error=f"render {type(e).__name__}: {e}"[:200])
            finally:
                await pg.close()
