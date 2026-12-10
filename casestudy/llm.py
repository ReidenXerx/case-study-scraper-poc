"""LLM stage: turn a compact evidence pack into a clean list of client companies.

Cost levers used here:
  * Claude Haiku 5.5 ($0.10 / $0.50 per MTok in/out for prompts <= 100K tokens)
  * Message Batches API for bulk runs: -50% on all tokens
  * Frozen system prompt with cache_control: repeated across 25k calls, read at 0.1x
  * Thinking disabled + effort "low": extraction from a short list needs no reasoning tokens
  * Structured output (json_schema): no retries for malformed JSON, minimal output tokens
"""
from __future__ import annotations

import asyncio
import json
import re
import time

import anthropic

MODEL = "claude-haiku-5-5"
# $ per million tokens (Claude API, prompts <= 100K tokens). Batch = 50% of these.
PRICES = {
    "claude-haiku-5-5": {"input": 0.10, "output": 0.50, "cache_write": 0.125, "cache_read": 0.01},
}

SYSTEM = """You extract client company names from case-study evidence scraped from one company's website.

Input: a compact evidence pack for one website (the "site owner"). It was produced by a scraper, not a human, and contains:
- HUB PAGE: a page that lists case studies / customer stories / portfolio work. Each "- /path :: text" line is a link on that page: its URL path and its visible card text (titles, teasers, image alt text in [img: ...]).
- headings: headings found on the hub page.
- logo images: alt texts of logo images (often client logo walls).
- OTHER CASE-STUDY URLS: URL paths of case-study pages found in the sitemap. The slug often contains the client name (e.g. /work/acme-corp-rebrand -> Acme Corp).
- DETAIL PAGES: <title> and <h1> of a few individual case-study pages.
- HOMEPAGE logo images / outbound links: logo alt texts and links to other companies' websites ("notion.com [Notion]") from the homepage.
- "NO CASE-STUDY PAGES FOUND. HOMEPAGE ONLY": the site has no case-study pages; you only get homepage sections that may list clients (logos, outbound links).

Task: list the client / customer organisations that are the subject of the site owner's case studies, customer stories or portfolio projects. For investment firms, portfolio companies count as clients.

Rules:
1. Output the organisation's proper name only, in natural capitalisation: "Acme Corp", not "How Acme Corp grew revenue 3x" or "acme-corp".
2. Recover names from slugs when the slug clearly contains one ("/customers/notion" -> "Notion"). Do not output slug fragments that are project descriptions ("/work/ecommerce-redesign" has no client name).
3. Never output: the site owner itself, its founders or staff; generic or anonymised labels ("Fintech startup", "A leading US bank", "Healthcare", "B2B Fintech Innovator", "Premium Supplement Brand", "National Dental Association": a description instead of a proper name); service, product, industry or category names; navigation items; awards; people's names unless they are clearly the client brand.
4. Put a company in case_studies when the company has its own case-study / story / project / portfolio card or page. Put it in client_logos when it only appears in a logo wall or as an outbound link in a clients / portfolio / "trusted by" section. Outbound links to press articles, tools, social networks and platforms (LinkedIn, Medium, Pinterest, YouTube, Clutch...) or the site's own sister brands are not clients.
5. has_case_studies = true if the site has case-study, customer-story or portfolio content about clients, even when no client name can be recovered. false if the evidence is only blog posts, product pages, job posts, stories about individual people (students, employees), or a homepage logo wall / link list. You may still return client_logos when has_case_studies is false.
6. Do not invent anything. Every name you return must be readable in the evidence. Deduplicate; if a company appears both as a case study and as a logo, return it only in case_studies.
7. Return at most 100 companies, case studies first. Output names only: case-study page paths are matched back from the evidence by code.

Example
Evidence:
SITE: brightpixel.io  (homepage title: BrightPixel - Product design studio)
HUB PAGE /work  title: Our Work | BrightPixel
  - /work/fintory-mobile-banking :: Fintory - Rebuilding mobile banking for 2M users
  - /work/ecommerce-replatform :: E-commerce replatform for a European fashion retailer
  - /work/greenleaf :: [img: GreenLeaf Energy logo]
  logo images: Fintory, GreenLeaf Energy, Northwind
OTHER CASE-STUDY URLS (from sitemap/links): /work/orbit-health-app
Output:
{"has_case_studies": true, "case_studies": ["Fintory", "GreenLeaf Energy", "Orbit Health"], "client_logos": ["Northwind"]}
"""

# Names only: per-company URLs and "kind" keys tripled the output tokens (output is ~5x the input price).
SCHEMA = {
    "type": "object",
    "properties": {
        "has_case_studies": {"type": "boolean"},
        "case_studies": {"type": "array", "items": {"type": "string"}},
        "client_logos": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["has_case_studies", "case_studies", "client_logos"],
    "additionalProperties": False,
}

_CARD = re.compile(r"^\s*- (/\S*) :: (.*)$")
_PATH = re.compile(r"(?<![\w.])(/[\w\-./%]+)")


def _norm(t: str) -> str:
    return re.sub(r"[^a-z0-9]", "", t.lower())


def to_companies(parsed: dict, evidence: str) -> list[dict]:
    """LLM names -> [{name, kind, url}], recovering each case study's page path from the evidence."""
    m = re.match(r"SITE: (\S+)", evidence)
    owner = _norm(m.group(1).split(".")[0]) if m else ""
    cards, paths = [], []
    for line in evidence.splitlines():
        m = _CARD.match(line)
        if m:
            cards.append((m.group(1), _norm(m.group(2)), _norm(m.group(1))))
        elif "CASE-STUDY URLS" in line or line.startswith("  /"):
            paths += _PATH.findall(line)

    def find(name: str) -> str:
        n = _norm(name)
        if len(n) < 3:
            return ""
        for path, text, npath in cards:
            if n in npath:
                return path
        for path, text, npath in cards:
            if n in text:
                return path
        return next((p for p in paths if n in _norm(p)), "")

    out, seen = [], set()
    for kind, key in (("case_study", "case_studies"), ("client_logo", "client_logos")):
        for name in parsed.get(key) or []:
            name = name.strip()
            if not name or name.lower() in seen or (len(owner) >= 4 and owner in _norm(name)):
                continue
            seen.add(name.lower())
            out.append({"name": name, "kind": kind, "url": find(name) if kind == "case_study" else ""})
    return out


def build_params(evidence: str, model: str = MODEL) -> dict:
    return {
        "model": model,
        "max_tokens": 4096,
        "system": [{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": evidence}],
        "thinking": {"type": "disabled"},
        "output_config": {"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
    }


def usage_dict(u) -> dict:
    return {
        "input": getattr(u, "input_tokens", 0) or 0,
        "output": getattr(u, "output_tokens", 0) or 0,
        "cache_write": getattr(u, "cache_creation_input_tokens", 0) or 0,
        "cache_read": getattr(u, "cache_read_input_tokens", 0) or 0,
    }


def cost(usage: dict, model: str = MODEL, batch: bool = False) -> float:
    p = PRICES[model]
    c = sum(usage.get(k, 0) * p[k] for k in p) / 1_000_000
    return c * (0.5 if batch else 1.0)


def parse_message(msg) -> tuple[dict | None, str | None]:
    if msg.stop_reason == "refusal":
        return None, "refusal"
    if msg.stop_reason == "max_tokens":
        return None, "max_tokens"
    text = next((b.text for b in msg.content if b.type == "text"), "")
    try:
        return json.loads(text), None
    except json.JSONDecodeError as e:
        return None, f"bad json: {e}"


async def run_realtime(items: list[tuple[str, str]], model: str = MODEL, concurrency: int = 8,
                       log=print) -> dict[str, tuple[dict | None, dict, str | None]]:
    """items: [(key, evidence)] -> {key: (parsed, usage, error)}"""
    client = anthropic.AsyncAnthropic(max_retries=4)
    sem = asyncio.Semaphore(concurrency)
    out: dict[str, tuple[dict | None, dict, str | None]] = {}

    async def one(key: str, ev: str):
        async with sem:
            try:
                msg = await client.messages.create(**build_params(ev, model))
            except anthropic.APIStatusError as e:
                out[key] = (None, {}, f"api {e.status_code}: {e.message}"[:200])
                return
            except anthropic.APIConnectionError as e:
                out[key] = (None, {}, f"connection: {e}"[:200])
                return
            parsed, err = parse_message(msg)
            out[key] = (parsed, usage_dict(msg.usage), err)

    # Warm the prompt cache with the first request, then fan out so the rest read it.
    if items:
        await one(*items[0])
        await asyncio.gather(*(one(k, ev) for k, ev in items[1:]))
    await client.close()
    return out


def run_batch(items: list[tuple[str, str]], model: str = MODEL, poll_s: int = 30,
              log=print) -> dict[str, tuple[dict | None, dict, str | None]]:
    """Message Batches API: 50% cheaper, async (most batches finish < 1h). Up to 100k requests/batch."""
    client = anthropic.Anthropic(max_retries=4)
    batch = client.messages.batches.create(
        requests=[{"custom_id": key, "params": build_params(ev, model)} for key, ev in items]
    )
    log(f"batch {batch.id} submitted ({len(items)} requests)")
    while True:
        batch = client.messages.batches.retrieve(batch.id)
        if batch.processing_status == "ended":
            break
        rc = batch.request_counts
        log(f"  batch {batch.processing_status}: processing={rc.processing} succeeded={rc.succeeded} errored={rc.errored}")
        time.sleep(poll_s)
    out: dict[str, tuple[dict | None, dict, str | None]] = {}
    for r in client.messages.batches.results(batch.id):
        if r.result.type == "succeeded":
            parsed, err = parse_message(r.result.message)
            out[r.custom_id] = (parsed, usage_dict(r.result.message.usage), err)
        elif r.result.type == "errored":
            out[r.custom_id] = (None, {}, f"errored: {r.result.error.error.type}")
        else:
            out[r.custom_id] = (None, {}, r.result.type)
    return out
