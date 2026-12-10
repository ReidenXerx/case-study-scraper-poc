"""Per-domain pipeline: discover case-study pages and build a compact evidence pack.

Cost principle: the LLM never sees raw HTML. We send it a few hundred tokens of
pre-filtered signals: card titles, link slugs, logo alt texts, page titles.
Domains with no case-study signal never reach the LLM at all.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import asdict, dataclass, field
from urllib.parse import urlsplit

from selectolax.lexbor import LexborHTMLParser as HTMLParser

from . import urls as U
from urllib.parse import unquote

from .fetch import Fetcher, Page

PROBE_PATHS = ["/case-studies", "/customers", "/clients", "/work", "/portfolio", "/success-stories"]
MAX_HUBS = 2
MAX_DETAIL_FETCH = 5
MAX_SITEMAP_FILES = 6
MAX_EVIDENCE_CHARS = 10000  # ~2.5k tokens hard cap per domain
LOGO_HINT = re.compile(r"logo|client|customer|partner|brand|trusted", re.I)
SITEMAP_PRIORITY = re.compile(r"case|portfolio|work|project|customer|client|stor|referen|success", re.I)
SITEMAP_SKIP = re.compile(r"post|blog|product|tag|categor|author|image|video|news|event|job|career|attach|"
                          r"media|glossary|doc|help|support|faq|integration|template|webinar|podcast|press|"
                          r"location|store|shop|collection|lang|locale|-(de|fr|es|it|pt|nl|ja|ko|zh)\b", re.I)
GENERIC_CTA = re.compile(r"^(read|view|see|learn|explore|discover|watch|open)( the| full| more| our)*"
                         r"( more| story| case study| case| project| details| work)?\s*[→›>»]?$", re.I)
MAX_CARD_LINES = 120
SOCIAL = re.compile(r"(^|\.)(linkedin|instagram|facebook|twitter|x|youtube|youtu|vimeo|tiktok|pinterest|medium|"
                    r"github|google|apple|wa|t|threads|behance|dribbble|spotify|soundcloud|wordpress|wix|"
                    r"squarespace|webflow|shopify|hubspot|calendly|typeform|bit)\.[a-z.]+$", re.I)
SECTION_RE = re.compile(r"portfolio|our clients|clients|selected work|our work|projects|case stud|trusted by|"
                        r"who we('ve)? work(ed)? with|brands we|companies we|our companies|investments|"
                        r"backed|partners|customers", re.I)
MIN_OUTBOUND = 4


@dataclass
class DomainResult:
    domain: str
    status: str = "pending"  # ok | no_case_studies | unreachable | blocked | error
    final_url: str = ""
    hubs: list[str] = field(default_factory=list)
    detail_urls: list[str] = field(default_factory=list)
    evidence: str = ""
    slug_names: list[str] = field(default_factory=list)
    js_heavy: bool = False
    rendered: bool = False
    source: str = "live"  # live | commoncrawl
    notes: list[str] = field(default_factory=list)
    # filled by LLM stage
    has_case_studies: bool | None = None
    companies: list[dict] = field(default_factory=list)
    llm_usage: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------- HTML helpers

def parse(html: str) -> HTMLParser:
    tree = HTMLParser(html)
    for sel in ("script", "style", "noscript", "svg", "template", "iframe"):
        for n in tree.css(sel):
            n.decompose()
    return tree


def squash(s: str | None, n: int = 160) -> str:
    s = re.sub(r"\s+", " ", s or "").strip()
    return s[:n]


def page_title(tree: HTMLParser) -> str:
    og = tree.css_first('meta[property="og:title"]')
    if og and og.attributes.get("content"):
        return squash(og.attributes["content"], 140)
    t = tree.css_first("title")
    return squash(t.text() if t else "", 140)


def links(tree: HTMLParser, base: str) -> list[tuple[str, str, list[str]]]:
    """(url, anchor_text, img_alts) for every <a href>."""
    out = []
    for a in tree.css("a[href]"):
        u = U.clean_url(base, a.attributes.get("href") or "")
        if not u:
            continue
        alts = [squash(i.attributes.get("alt"), 80) for i in a.css("img") if i.attributes.get("alt")]
        text = squash(a.text(separator=" ", strip=True), 200)
        if not text:
            text = squash(a.attributes.get("aria-label") or a.attributes.get("title"), 120)
        out.append((u, text, [x for x in alts if x]))
    return out


def logo_alts(tree: HTMLParser, limit: int = 40) -> list[str]:
    """Alt text of images that look like client logos."""
    seen, out = set(), []
    for img in tree.css("img"):
        alt = squash(img.attributes.get("alt"), 60)
        src = img.attributes.get("src") or img.attributes.get("data-src") or ""
        cls = (img.attributes.get("class") or "") + " " + ((img.parent.attributes.get("class") or "") if img.parent else "")
        if not (LOGO_HINT.search(alt) or LOGO_HINT.search(src) or LOGO_HINT.search(cls)):
            continue
        name = alt or re.sub(r"[-_]+", " ", src.rsplit("/", 1)[-1].rsplit(".", 1)[0])
        name = unquote(name.split("?")[0])
        name = re.sub(r"^[0-9a-f]{16,}[\s_-]*", "", name, flags=re.I)
        name = re.sub(r"\b(vector|layer|group|union|frame|rectangle|asset|clip path)\s*\(?\d*\)?", "", name, flags=re.I)
        name = re.sub(r"\b(logo|logotype|image|img|icon|white|black|color|colour|svg|png|bw|grey|gray|mono)\b", "", name, flags=re.I)
        name = re.sub(r"[-_]{2,}|\s{2,}", " ", name).strip(" -_|.")
        if 1 < len(name) <= 50 and name.lower() not in seen:
            seen.add(name.lower())
            out.append(name)
        if len(out) >= limit:
            break
    return out


def headings(tree: HTMLParser, limit: int = 40) -> list[str]:
    seen, out = set(), []
    for h in tree.css("h1, h2, h3, h4"):
        t = squash(h.text(separator=" ", strip=True), 120)
        if t and t.lower() not in seen and len(t) > 2:
            seen.add(t.lower())
            out.append(t)
        if len(out) >= limit:
            break
    return out


def outbound_links(tree: HTMLParser, base: str, site_domain: str, limit: int = 60) -> list[str]:
    """External company links ('notion.com [Notion]'), social/platform links removed."""
    seen, out = set(), []
    for url, text, alts in links(tree, base):
        host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
        if not host or U.same_site(url, site_domain) or SOCIAL.search(host) or host in seen:
            continue
        seen.add(host)
        label = squash(text or " ".join(alts), 60)
        out.append(f"{host} [{label}]" if label and label.lower() != host else host)
        if len(out) >= limit:
            break
    return out


def section_headings(tree: HTMLParser) -> list[str]:
    return [h for h in headings(tree, 80) if SECTION_RE.search(h) and len(h) < 80]


def visible_text_len(tree: HTMLParser) -> int:
    body = tree.body
    return len(squash(body.text(separator=" ", strip=True), 100000)) if body else 0


# ---------------------------------------------------------------- discovery

async def sitemap_urls(f: Fetcher, origin: str) -> list[str]:
    """Collect candidate URLs from robots.txt-declared sitemaps (or the usual locations)."""
    robots = await f.get(origin + "/robots.txt", kind="robots")
    maps = []
    if robots.ok:
        maps = re.findall(r"(?im)^\s*sitemap:\s*(\S+)", robots.text)
    if not maps:
        maps = [origin + "/sitemap.xml", origin + "/sitemap_index.xml"]
    found: list[str] = []
    queue = list(dict.fromkeys(maps))[:4]
    fetched = 0
    while queue and fetched < MAX_SITEMAP_FILES:
        sm = queue.pop(0)
        p = await f.get(sm, kind="sitemap")
        fetched += 1
        if not p.ok or "<" not in p.text[:500]:
            continue
        locs = re.findall(r"<loc>\s*(?:<!\[CDATA\[)?\s*([^<\]\s]+)", p.text)
        if "<sitemapindex" in p.text[:2000]:
            # skip blog/product/media sitemaps (the bulk of the bytes), prioritise case-study-ish ones
            names = [(u, u.rsplit("/", 1)[-1]) for u in locs]
            kept = [u for u, n in names if SITEMAP_PRIORITY.search(n) or not SITEMAP_SKIP.search(n)]
            kept.sort(key=lambda u: 0 if SITEMAP_PRIORITY.search(u.rsplit("/", 1)[-1]) else 1)
            queue.extend(kept[: MAX_SITEMAP_FILES])
        else:
            found.extend(locs)
    return found


async def probe(f: Fetcher, origin: str) -> list[Page]:
    pages = await asyncio.gather(*(f.get(origin + p, kind="probe") for p in PROBE_PATHS))
    good = []
    for p in pages:
        if not p.ok:
            continue
        kind, _ = U.classify(p.url)  # redirected to "/" -> kind none
        if kind != "hub":
            continue
        t = parse(p.text)
        h1 = t.css_first("h1")
        label = page_title(t) + " " + (h1.text() if h1 else "")
        if U.ANCHOR_RE.search(label) or SECTION_RE.search(label):  # an SPA shell / soft-404 has neither
            good.append(p)
    return good


# ---------------------------------------------------------------- main per-domain flow

def needs_render(tree: HTMLParser, base: str, site_domain: str) -> bool:
    internal = len({urlsplit(u).path.rstrip("/") for u, _, _ in links(tree, base) if U.same_site(u, site_domain)} - {""})
    return visible_text_len(tree) < 400 or internal < 3


async def process_domain(f: Fetcher, raw_domain: str, renderer=None, cc=None) -> DomainResult:
    domain = U.normalize_domain(raw_domain)
    res = DomainResult(domain=domain or raw_domain)
    if not domain:
        res.status = "error"
        res.notes.append("empty domain")
        return res

    home = await f.get_homepage(domain)
    src = f  # where pages come from: the live site, or the Common Crawl archive
    archive = None
    if not home.ok:
        res.status = "blocked" if home.status in (401, 403, 429, 503) else "unreachable"
        res.notes.append(home.error or f"HTTP {home.status}")
        if cc is None:
            return res
        from .commoncrawl import ArchiveSource
        caps = await cc.captures(domain)
        if "__blocked__" in caps:
            res.notes.append(f"Common Crawl was blocked too ({caps['__blocked__']['count']} non-200 captures)")
            return res
        if "__error__" in caps:
            res.notes.append("Common Crawl index unavailable (retry later)")
            return res
        if not caps:
            res.notes.append("not in Common Crawl")
            return res
        archive = ArchiveSource(cc, caps)
        h = await archive.get_homepage(domain)
        if not h.ok:
            res.notes.append(f"Common Crawl: {len(caps)} pages but no homepage capture")
            # still usable: build from captured URLs alone
            h = Page(url=f"https://{domain}/", status=200, text="<html><body></body></html>")
        home, src, renderer = h, archive, None
        res.source = "commoncrawl"
        res.notes.append(f"live site unavailable; using Common Crawl archive ({len(caps)} pages, newest {archive.newest})")
    res.final_url = home.url
    site_domain = U.normalize_domain(home.url)  # follow redirects to a new brand domain
    u = urlsplit(home.url)
    origin = f"{u.scheme}://{u.netloc}"

    home_tree = parse(home.text)
    if needs_render(home_tree, home.url, site_domain):
        res.js_heavy = True
        if renderer is not None:
            r = await renderer.get(home.url, kind="render_home")
            if r.ok:
                home, home_tree = r, parse(r.text)
                res.rendered = True
            else:
                res.notes.append(r.error or f"render HTTP {r.status}")

    hub_scores: dict[str, int] = {}
    details: dict[str, str] = {}  # url -> best anchor text ("" if from sitemap)

    def consider(url: str, text: str = "", source: str = "") -> None:
        if not U.same_site(url, site_domain):
            return
        kind, score = U.classify(url)
        if kind == "hub":
            weak = U.segments(url)[-1] in U.WEAK_SEGMENTS
            if weak and source == "home" and not U.ANCHOR_RE.search(text or ""):
                return
            if weak and source == "sitemap":
                score -= 1
            hub_scores[url] = max(hub_scores.get(url, 0), score + (2 if source == "home" else 0))
        elif kind == "detail":
            su = urlsplit(url)
            same_host = (su.hostname or "").removeprefix("www.") == (u.hostname or "").removeprefix("www.")
            url = f"{origin if same_host else su.scheme + '://' + su.netloc}{su.path.rstrip('/')}"
            if text and len(text) > len(details.get(url, "")):
                details[url] = text
            else:
                details.setdefault(url, "")
            h = U.hub_of(url)
            if h:
                hub_scores[h] = max(hub_scores.get(h, 0), score - 1)

    home_links = links(home_tree, home.url)
    for url, text, alts in home_links:
        consider(url, text or " ".join(alts), "home")

    try:
        for url in (archive.urls if archive else await sitemap_urls(f, origin)):
            consider(U.clean_url(origin, url) or "", "", "sitemap")
    except Exception as e:  # sitemap problems must never kill the domain
        res.notes.append(f"sitemap: {type(e).__name__}")

    probed: dict[str, Page] = {}
    if not hub_scores and not details and archive is None:
        for p in await probe(f, origin):
            hub_scores[U.clean_url(p.url, p.url) or p.url] = 5
            probed[U.clean_url(p.url, p.url) or p.url] = p

    # weak-only signals (e.g. /work with nothing under it) are not enough on their own
    ranked = sorted(hub_scores, key=lambda h: (-hub_scores[h], len(h)))
    # one hub per locale-free path: /case-studies, /de/case-studies, /case-studies/ are the same hub
    by_key: dict[str, str] = {}
    for h in ranked:
        by_key.setdefault("/".join(U.segments(h)), h)
    hubs = list(by_key.values())[:MAX_HUBS]
    if not hubs and not details:
        # Small firms often have no case-study pages, only a homepage section
        # ("Portfolio", "Our clients", "Trusted by") with logos or links to client sites.
        secs = section_headings(home_tree)
        outb = outbound_links(home_tree, home.url, site_domain)
        logos = logo_alts(home_tree)
        if secs and (len(outb) >= MIN_OUTBOUND or len(logos) >= MIN_OUTBOUND):
            ev = [f"SITE: {site_domain}  (homepage title: {page_title(home_tree)})",
                  "NO CASE-STUDY PAGES FOUND. HOMEPAGE ONLY:",
                  "  section headings: " + " | ".join(secs[:15])]
            if outb:
                ev.append("  outbound links: " + ", ".join(outb))
            if logos:
                ev.append("  logo images: " + ", ".join(logos))
            res.evidence = "\n".join(ev)[:MAX_EVIDENCE_CHARS]
            res.status = "ok"
            res.notes.append("homepage section only")
            return res
        res.status = "no_case_studies"
        if logos:
            res.notes.append(f"homepage logos only: {len(logos)}")
        return res

    # ---- fetch hub pages
    lines: list[str] = [f"SITE: {site_domain}  (homepage title: {page_title(home_tree)})"]
    hub_pages = await asyncio.gather(*(
        asyncio.sleep(0, probed[h]) if h in probed else src.get(h, kind="hub") for h in hubs
    ))
    described = 0
    for h, p in zip(hubs, hub_pages):
        if not p.ok:
            res.notes.append(f"hub {h} -> {p.status or p.error}")
            continue
        if urlsplit(p.url).path in ("", "/"):
            res.notes.append(f"hub {h} redirects to homepage")
            continue
        if p.url.rstrip("/") in (x.rstrip("/") for x in res.hubs):
            continue
        t = parse(p.text)
        if renderer is not None and needs_render(t, p.url, site_domain):
            r = await renderer.get(p.url, kind="render_hub")
            if r.ok:
                p, t = r, parse(r.text)
                res.rendered = True
        res.hubs.append(p.url)
        for n in t.css("nav, header, footer, [role=navigation], [aria-hidden=true]"):
            n.decompose()  # menus repeat on every page and only add noise / tokens
        if visible_text_len(t) < 400:
            res.js_heavy = True
        hub_path = urlsplit(p.url).path.rstrip("/")
        lines.append(f"\nHUB PAGE {hub_path or '/'}  title: {page_title(t)}")
        cards: dict[str, list[str]] = {}
        for url, text, alts in links(t, p.url):
            if not U.same_site(url, site_domain):
                continue
            path = urlsplit(url).path.rstrip("/")
            kind, _ = U.classify(url)
            under_hub = bool(hub_path) and path.startswith(hub_path + "/") and kind != "none"
            if kind != "detail" and not under_hub:
                continue
            consider(url, text, "hub")
            parts = cards.setdefault(path, [])
            for piece in [text] + [f"[img: {a}]" for a in alts[:2]]:
                piece = squash(piece, 160)
                if piece and not GENERIC_CTA.match(piece) and piece not in parts:
                    parts.append(piece)
        card_lines = [f"  - {path} :: {squash(' '.join(parts), 220)}".rstrip(": ") for path, parts in cards.items()]
        # descriptive cards first: they carry the client name; bare slugs are kept after
        card_lines.sort(key=lambda c: 0 if " :: " in c else 1)
        described += sum(1 for c in card_lines if " :: " in c)
        lines.extend(card_lines[:MAX_CARD_LINES])
        hs = headings(t, 30)
        if hs:
            lines.append("  headings: " + " | ".join(hs))
        la = logo_alts(t)
        if la:
            lines.append("  logo images: " + ", ".join(la))

    res.detail_urls = list(details)[:200]
    slugs = [U.segments(d)[-1] for d in details]
    res.slug_names = [n for n in dict.fromkeys(U.slug_to_name(s) for s in slugs) if n][:100]

    # Sitemap-only detail URLs not shown on the hub page: list their slugs (cheap signal)
    unseen = [d for d in details if urlsplit(d).path.rstrip("/") not in "\n".join(lines)]
    if unseen:
        lines.append("\nOTHER CASE-STUDY URLS (from sitemap/links): " + ", ".join(
            urlsplit(d).path.rstrip("/") for d in unseen[:80]))

    # Thin evidence -> open a few detail pages for their <title>/<h1> (still no full text to the LLM)
    if described < 3 and details:
        picks = list(details)[:MAX_DETAIL_FETCH]
        pages = await asyncio.gather(*(src.get(d, kind="detail") for d in picks))
        dl = []
        for d, p in zip(picks, pages):
            if not p.ok:
                continue
            t = parse(p.text)
            h1 = t.css_first("h1")
            dl.append(f"  - {urlsplit(d).path.rstrip('/')} :: title: {page_title(t)} | h1: {squash(h1.text() if h1 else '', 120)}")
        if dl:
            lines.append("\nDETAIL PAGES:")
            lines.extend(dl)

    hl = logo_alts(home_tree, 30)
    if hl:
        lines.append("\nHOMEPAGE logo images: " + ", ".join(hl))
    if section_headings(home_tree):
        ob = outbound_links(home_tree, home.url, site_domain, 30)
        if len(ob) >= MIN_OUTBOUND:
            lines.append("HOMEPAGE outbound links: " + ", ".join(ob))

    ev = "\n".join(lines)
    if len(ev) > MAX_EVIDENCE_CHARS:
        ev = ev[:MAX_EVIDENCE_CHARS] + "\n[truncated]"
    res.evidence = ev
    res.status = "ok" if res.hubs or details else "no_case_studies"
    if res.js_heavy:
        res.notes.append("low static text: page may be JS-rendered")
    return res
