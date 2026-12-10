"""URL classification: is this a case-study hub, a case-study detail page, or noise?

Everything here is pure string matching, free to run on millions of URLs.
"""
from __future__ import annotations

import re
from urllib.parse import urljoin, urlsplit, urlunsplit

# Path segments that name a case-study / client-work section.
# Multilingual on purpose: lead lists are worldwide.
HUB_SEGMENTS = {
    # en
    "case-studies", "case-study", "casestudies", "casestudy", "case_studies", "cases",
    "customers", "customer-stories", "customer-story", "customer-success", "customer-success-stories",
    "clients", "client-stories", "client-success", "our-clients", "client-work",
    "success-stories", "success-story", "successstories",
    "portfolio", "our-portfolio", "work", "our-work", "selected-work", "featured-work",
    "projects", "our-projects", "showcase", "stories", "references", "results",
    # investors: portfolio companies play the role of clients
    "investments", "investment", "portfolio-companies", "our-companies", "companies",
    # de / nl / fr / es / it / pt / pl
    "referenzen", "kunden", "projekte", "fallstudien", "kundenprojekte", "erfolgsgeschichten",
    "klanten", "projecten", "referenties",
    "realisations", "references-clients", "etudes-de-cas", "cas-clients", "nos-realisations",
    "casos-de-exito", "casos-de-estudio", "clientes", "proyectos", "casos",
    "casi-studio", "progetti", "clienti", "casi-di-successo",
    "cases-de-sucesso", "projetos", "realizacje", "klienci", "portfolio-projects",
}
# Substrings that are strong signals even inside longer segments ("our-case-studies-2024").
HUB_SUBSTRINGS = ("case-stud", "casestud", "case_stud", "success-stor", "customer-stor", "client-stor",
                  "fallstud", "casos-de-exito", "etudes-de-cas")

# Weak segments are only accepted as hubs when the anchor text/title also matches.
WEAK_SEGMENTS = {"work", "projects", "stories", "results", "cases", "references", "showcase",
                 "companies", "investment"}

ANCHOR_RE = re.compile(
    r"\b(case stud(y|ies)|customer stor(y|ies)|success stor(y|ies)|client stor(y|ies)|"
    r"our work|selected work|featured work|our clients|clients|customers|portfolio|"
    r"projects|showcase|work|references|referenzen|kunden|projekte|r[ée]alisations|"
    r"casos de [ée]xito|clientes|klanten|cases|investments|portfolio companies)\b",
    re.I,
)

NOISE_SEGMENTS = {
    "tag", "tags", "category", "categories", "author", "page", "feed", "amp", "wp-json",
    "careers", "jobs", "login", "signin", "signup", "cart", "checkout", "privacy", "terms",
    "cookie-policy", "search", "wp-content", "cdn-cgi", "attachment",
}
BLOG_SEGMENTS = {"blog", "news", "insights", "articles", "article", "resources", "post", "posts", "press"}
NOISE_LAST = re.compile(r"\.(pdf|jpe?g|png|gif|svg|webp|mp4|zip|css|js|xml|json)$", re.I)
NON_SLUG = {"all", "index", "overview", "featured", "latest", "industries", "industry", "services",
            "filter", "search", "contact", "about", "directory", "topics", "topic", "type", "types"}
# /case-studies/<one of these>/<x> is a listing/filter page, not a case study
CATEGORY_PREFIX = {"industry", "industries", "category", "categories", "type", "types", "directory",
                   "topic", "topics", "service", "services", "solution", "solutions", "sector", "sectors",
                   "tag", "filter", "region", "page"}


def normalize_domain(raw: str) -> str:
    raw = raw.strip().lower()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "http://" + raw
    host = urlsplit(raw).hostname or ""
    return host.removeprefix("www.").strip(".")


def same_site(url: str, domain: str) -> bool:
    host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
    return host == domain or host.endswith("." + domain)


def clean_url(base: str, href: str) -> str | None:
    if not href or href.startswith(("mailto:", "tel:", "javascript:", "#", "data:")):
        return None
    u = urlsplit(urljoin(base, href.strip()))
    if u.scheme not in ("http", "https"):
        return None
    path = re.sub(r"/{2,}", "/", u.path or "/")
    return urlunsplit((u.scheme, u.netloc.lower(), path, "", ""))


def segments(url: str) -> list[str]:
    path = urlsplit(url).path.lower()
    # drop locale prefixes like /en/, /en-us/, /de/
    segs = [s for s in path.split("/") if s]
    if segs and re.fullmatch(r"[a-z]{2}(-[a-z]{2})?", segs[0]):
        segs = segs[1:]
    return segs


def _hub_index(segs: list[str]) -> int:
    """Index of the hub segment in the path, or -1."""
    for i, s in enumerate(segs):
        if s in HUB_SEGMENTS or any(k in s for k in HUB_SUBSTRINGS):
            return i
    return -1


def classify(url: str) -> tuple[str, int]:
    """Return (kind, score). kind in {"hub", "detail", "none"}."""
    segs = segments(url)
    if not segs or NOISE_LAST.search(segs[-1]) or any(s in NOISE_SEGMENTS for s in segs):
        return "none", 0
    i = _hub_index(segs)
    if i < 0:
        return "none", 0
    hub_seg = segs[i]
    # "/blog/365-days-of-seo-a-case-study" is one article, not a case-study section
    if i > 0 and segs[i - 1] in BLOG_SEGMENTS and hub_seg not in HUB_SEGMENTS:
        return ("detail", 3) if i == len(segs) - 1 else ("none", 0)
    strong = hub_seg not in WEAK_SEGMENTS
    base = 10 if any(k in hub_seg for k in HUB_SUBSTRINGS) or "customer" in hub_seg or "client" in hub_seg else 6
    if not strong:
        base = 3
    rest = segs[i + 1:]
    if not rest:
        return "hub", base + (2 if i == 0 else 0)
    if len(rest) == 1 and rest[0] not in NON_SLUG and not rest[0].isdigit():
        return "detail", base
    if rest[0] in CATEGORY_PREFIX:
        return "none", 0
    if len(rest) <= 2:
        return "detail", base - 2
    return "none", 0


def hub_of(url: str) -> str | None:
    """For a detail URL, return its hub URL (/case-studies/acme -> /case-studies)."""
    segs_full = [s for s in urlsplit(url).path.split("/") if s]
    segs = segments(url)
    i = _hub_index(segs)
    if i < 0 or (i > 0 and segs[i - 1] in BLOG_SEGMENTS and segs[i] not in HUB_SEGMENTS):
        return None
    offset = len(segs_full) - len(segs)
    u = urlsplit(url)
    return urlunsplit((u.scheme, u.netloc, "/" + "/".join(segs_full[: offset + i + 1]), "", ""))


STOP_TOKENS = {
    "case", "study", "studies", "casestudy", "success", "story", "stories", "customer", "client",
    "how", "we", "our", "the", "a", "an", "and", "for", "with", "to", "of", "in", "on", "by",
    "helped", "helps", "project", "work", "portfolio", "website", "redesign", "app", "web",
}


def slug_to_name(slug: str) -> str:
    """'acme-corp-case-study' -> 'Acme Corp'. Crude, only a hint for the LLM / no-LLM fallback."""
    slug = re.sub(r"\.(html?|php|aspx?)$", "", slug)
    toks = [t for t in re.split(r"[-_]+", slug) if t and not t.isdigit()]
    out = []
    for t in toks:
        if t.lower() in STOP_TOKENS:
            if out:
                break
            continue
        out.append(t)
        if len(out) >= 4:
            break
    return " ".join(w.capitalize() if w.islower() else w for w in out)
