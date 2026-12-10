# Case Study Scraper — PoC

Takes a bulk list of company domains, finds each site's case studies / customer stories / portfolio, and returns the **client company names** behind them as CSV/JSON. Target: about the same cost as the client's current Haiku enrichment (**$12.50 per 25,000 domains**) or less.

## Quick start

```bash
uv venv -p 3.13 && uv pip install -e . playwright   # playwright: optional JS-render fallback (uses local Chrome)
echo "ANTHROPIC_API_KEY=..." > .env   # only needed for the LLM stage (env var also works; .env is gitignored)

# 1) scrape only, no LLM cost; names guessed from URL slugs (baseline + cost projection)
.venv/bin/casestudy run domains.csv --llm none

# 2) small PoC run, results in seconds-minutes
.venv/bin/casestudy run domains.csv --llm realtime

# 3) bulk run: Message Batches API, 50% cheaper, results usually < 1h
.venv/bin/casestudy run domains_25k.csv --llm batch

# flags: --no-render (skip headless Chrome), --no-archive (skip Common Crawl fallback)
```

Input: `.txt` (one domain per line) or `.csv` with a `domain` / `website` / `url` column. Messy values like `https://www.acme.com/about` are fine.

Output in `runs/<timestamp>/`:

| file | contents |
|---|---|
| `companies.csv` | `domain, company, kind (case_study / client_logo), case_study_url` |
| `domains.csv` | one row per domain: status, has_case_studies, counts, hub URLs, notes |
| `results.jsonl` | full record per domain (discovered URLs, the exact evidence sent to the LLM, token usage) |
| `summary.json` | counts, HTTP volume, tokens, actual $ and a projection to 25k domains |

## How it works: a funnel where each stage is cheaper than the next

```
25,000 domains
  │  Stage 1  HTTP only (httpx, async)            cost ≈ $0   ~7 requests/domain
  │    homepage + robots.txt + sitemap(s) (+ 6 path probes only if nothing found)
  │    URL classifier (multilingual: /case-studies, /customers, /work, /referenzen, /casos-de-exito …)
  │    → finds pages NOT linked from the homepage via the sitemap
  ├──► no case-study signal  → status=no_case_studies, never reaches the LLM ($0)
  ├──► unreachable / blocked → flagged, never reaches the LLM ($0)
  ▼
  Stage 2  Evidence pack (deterministic, ~1-2.5k tokens max)
  │    from 1–2 hub pages: card titles + link slugs + logo alt texts + headings
  │    (nav/header/footer stripped; "Read more" CTAs dropped; cards merged per URL)
  │    + sitemap slugs (/work/acme-corp-rebrand) + <title>/<h1> of ≤5 detail pages if cards are thin
  │    The LLM NEVER sees raw HTML. That is where the cost savings come from.
  ▼
  Stage 3  Claude Haiku 5.5, structured JSON output
       cached system prompt · thinking off · effort low · Batch API (-50%)
       → {has_case_studies, case_studies: [names], client_logos: [names]}
       names are matched back to their case-study URLs in code (no URLs in the output)
```

### Why it's cheap

| Lever | Effect |
|---|---|
| **Claude Haiku 5.5** instead of Haiku 4.5 | $0.10 / $0.50 per MTok vs $1 / $5: **10× cheaper** per token |
| **Batch API** | another −50% → $0.05 / $0.25 per MTok |
| **No LLM for sites without case studies** | typically a large share of a lead list costs $0 in LLM |
| **Evidence packs, not HTML** | ~1.5k tokens per site instead of 20–100k for raw pages |
| **Prompt caching** of the ~900-token system prompt | read at 0.1× price on every call after the first |
| **Thinking off + JSON schema** | no reasoning tokens, no retries for malformed JSON |
| **Names-only output** | output tokens cost 5× input; asking only for names (URLs recovered in code) cut output tokens by 73% |
| **Static HTTP, no headless browser / scraping API** | a single small VPS handles 25k domains; no per-request vendor fees |

### Results on the client's 25 test domains (`runs/client25_llm/`, live Haiku 5.5 run)

| outcome | domains | companies found |
|---|---|---|
| case studies / portfolio, names extracted | 10: tmpb2b (24), bigdecision (71), kw2marketing (18), halpern (~20), emilia.capital (19 portfolio cos.), gauthierdesigners (20), libertymarketing (22, **via Common Crawl**), optimiseoperations (7), bloofusion (5), infinitecreatives (8) | 191 case-study companies |
| homepage client section only (logo wall / client links) | 4: redconsultancy (28), trajectorycapital (12, portfolio), groupventuresinc (10), goldkeyevents (5) | 75 client-logo companies |
| LLM said "no case studies" (scraper had a weak signal) | 3: therightnote (blog posts), statetechmo (alumni stories), kisacoresearch (empty page) | 0, cost ~$0.0001 each |
| no case-study signal → **no LLM call, $0** | 6: mutualmortgage, stonewerxpromo, longevitypoint, rascalstudio, capritaurventures (archive), ogonagency (a miss) | |
| bot-protected (Cloudflare 403) | 2: quintessentially (Common Crawl blocked too), avalaraustin (not archived). Reported as `blocked`, not bypassed | |

Spot-check: names match the hub pages; case-study URLs recovered for every case-study company. Remaining noise: occasional project titles as names ("Rethinking Urban Living"), inconsistent capitalisation ("VIE DES ARTS"), a mention vs a client ("Black Pound Day"). A proper precision/recall number needs a labelled eval set (next steps).

Timing: scrape ~2–4 min (live domains ~8 s; the rest is the slow public Common Crawl index), LLM 17 calls in ~7 s.

### Cost per 25,000 domains (measured, from `summary.json`)

| | per 25,000 domains |
|---|---|
| LLM, realtime (measured: 17 calls, 15.8k input + 2.8k output tokens, $0.0033 for 25 domains) | **$3.27** |
| **LLM, Batch API** (measured: same 17 packs, 0 errors, done in ~3 min) | **$1.73** |
| HTTP | ~176k requests, ~12 GB; ~5k headless renders |
| Client's current benchmark | $12.50 |

68% of these 25 domains reached the LLM. Lead lists with fewer agencies / B2B firms will cost less, because domains with no case-study signal cost $0.

## Status of this PoC

- [x] Bulk input, async discovery, sitemap parsing, multilingual URL classifier, probes
- [x] Evidence-pack builder with hard token cap
- [x] Haiku 5.5 extraction: realtime + Batch API, prompt caching, structured output, cost accounting
- [x] `--llm none` mode (slug heuristics) for $0 baselines
- [x] Headless-Chrome fallback only for pages that are empty over plain HTTP
- [x] Homepage-only client sections (logo walls, outbound links to client / portfolio sites)
- [x] Common Crawl fallback for blocked / down sites (HTTP 200 captures only)
- [x] Full run with live LLM on the client's 25 domains, measured cost (above)
- [x] Batch API path run live (17 requests, 0 errors, ~3 min)
- [ ] Labelled eval set for precision / recall

## Known gaps → next steps for the full system

1. **JS-rendered sites**: done for homepages and hubs via Playwright (5/25 domains needed it). On a server use `playwright install chromium`.
2. **Bot-protected sites** (Cloudflare 403, 2/25): no bypass. The Common Crawl fallback uses archived pages only where the site let Common Crawl's crawler (which respects robots.txt) in; otherwise the domain stays `blocked`. For production: query Common Crawl's columnar index (Parquet on S3 via Athena/DuckDB) in one batch instead of the slow public API, and identify our own crawler honestly (user agent with contact URL, Cloudflare verified-bot program).
3. **robots.txt**: the scraper reads robots.txt for sitemaps; full Disallow compliance should be added before production.
4. **Hub pagination / "load more"**: partly covered by sitemap slugs; add `?page=2` / `/page/2` following.
5. **Scale-out**: replace the in-process run with a queue (Redis/SQS) + N stateless workers + Postgres; one Batch API job per 10–50k domains.
6. **Name normalization**: dedupe and normalize names across domains (e.g. "Dropbox" vs "Dropbox Sign"), optionally resolve each to a domain.
7. **Eval set**: 100 hand-labelled domains to track precision/recall as prompts and heuristics change.

## Code map

| file | role |
|---|---|
| `casestudy/fetch.py` | async httpx client, size cap, https/www/http fallback, request stats |
| `casestudy/urls.py` | domain normalization, hub/detail URL classifier, slug→name heuristic |
| `casestudy/site.py` | per-domain discovery and evidence-pack builder |
| `casestudy/commoncrawl.py` | Common Crawl fallback: CDX index lookup + WARC range reads |
| `casestudy/render.py` | optional headless-Chrome fallback for JS-only pages |
| `casestudy/llm.py` | prompt, JSON schema, realtime + batch runners, pricing |
| `casestudy/cli.py` | CLI, orchestration, outputs, cost projection |
