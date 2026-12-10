"""casestudy run domains.csv --llm realtime|batch|none --out runs/

Outputs (in the run directory):
  results.jsonl   full per-domain record (discovery, evidence, LLM output, usage)
  companies.csv   one row per (domain, company)
  domains.csv     one row per domain: status, has_case_studies, #companies, hubs
  summary.json    counts, timings, HTTP volume, tokens, $ cost and projection per 25k domains
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import sys
import time
from pathlib import Path

from . import llm


def load_dotenv(path: str = ".env") -> None:
    """Minimal .env loader (KEY=VALUE lines); real env vars win."""
    p = Path(path)
    if not p.is_file():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
from .fetch import Fetcher
from .site import DomainResult, process_domain
from .urls import normalize_domain


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def read_domains(path: str) -> list[str]:
    p = Path(path)
    rows: list[str] = []
    if p.suffix.lower() in (".csv", ".tsv"):
        with p.open(newline="", encoding="utf-8-sig") as fh:
            reader = csv.reader(fh, delimiter="\t" if p.suffix.lower() == ".tsv" else ",")
            data = list(reader)
        if not data:
            return []
        header = [h.strip().lower() for h in data[0]]
        col = next((i for i, h in enumerate(header) if h in ("domain", "website", "url", "company website", "site")), None)
        body = data[1:] if col is not None else data
        col = col or 0
        rows = [r[col] for r in body if len(r) > col]
    else:
        rows = p.read_text(encoding="utf-8").splitlines()
    seen, out = set(), []
    for r in rows:
        d = normalize_domain(r)
        if d and "." in d and d not in seen:
            seen.add(d)
            out.append(d)
    return out


async def scrape_all(domains: list[str], concurrency: int, domain_concurrency: int,
                     render: bool = True, archive: bool = True) -> tuple[list[DomainResult], Fetcher, object, object]:
    f = Fetcher(concurrency=concurrency)
    cc = None
    if archive:
        from .commoncrawl import CommonCrawl
        cc = CommonCrawl()
    renderer = None
    if render:
        try:
            from .render import Renderer
            renderer = await Renderer().start()
        except Exception as e:  # playwright / chrome missing -> static only
            log(f"render fallback disabled: {type(e).__name__}: {e}"[:200])
    dsem = asyncio.Semaphore(domain_concurrency)
    done = 0

    async def one(d: str) -> DomainResult:
        nonlocal done
        async with dsem:
            try:
                r = await asyncio.wait_for(process_domain(f, d, renderer, cc), timeout=240)
            except asyncio.TimeoutError:
                r = DomainResult(domain=d, status="error", notes=["domain timeout (240s)"])
            except Exception as e:  # never let one site kill the run
                r = DomainResult(domain=d, status="error", notes=[f"{type(e).__name__}: {e}"[:200]])
        done += 1
        log(f"[{done}/{len(domains)}] {d:<35} {r.status:<16} hubs={len(r.hubs)} details={len(r.detail_urls)} "
            f"ev={len(r.evidence)}ch{' rendered' if r.rendered else ''}{' ARCHIVE' if r.source != 'live' else ''}")
        return r

    results = await asyncio.gather(*(one(d) for d in domains))
    await f.close()
    if renderer is not None:
        await renderer.close()
    if cc is not None:
        await cc.close()
    return list(results), f, renderer, cc


def write_outputs(out_dir: Path, results: list[DomainResult], summary: dict) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    with (out_dir / "results.jsonl").open("w") as fh:
        for r in results:
            fh.write(json.dumps(r.to_dict(), ensure_ascii=False) + "\n")
    with (out_dir / "companies.csv").open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["domain", "company", "kind", "case_study_url"])
        for r in results:
            for c in r.companies:
                url = c.get("url") or ""
                if url.startswith("/") and r.final_url:
                    url = r.final_url.split("/", 3)[0] + "//" + r.final_url.split("/", 3)[2] + url
                w.writerow([r.domain, c.get("name", ""), c.get("kind", ""), url])
    with (out_dir / "domains.csv").open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["domain", "status", "has_case_studies", "n_case_study_companies", "n_logo_companies",
                    "hubs", "js_heavy", "notes"])
        for r in results:
            w.writerow([r.domain, r.status, r.has_case_studies,
                        sum(c.get("kind") == "case_study" for c in r.companies),
                        sum(c.get("kind") == "client_logo" for c in r.companies),
                        " ".join(r.hubs), r.js_heavy, "; ".join(r.notes)])
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2))


def main() -> None:
    ap = argparse.ArgumentParser(prog="casestudy")
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="scrape + extract")
    run.add_argument("input", help=".txt (one domain per line) or .csv with a domain/website column")
    run.add_argument("--out", default=None, help="run directory (default runs/<timestamp>)")
    run.add_argument("--llm", choices=["none", "realtime", "batch"], default="realtime")
    run.add_argument("--model", default=llm.MODEL)
    run.add_argument("--limit", type=int, default=0)
    run.add_argument("--concurrency", type=int, default=64, help="max parallel HTTP requests")
    run.add_argument("--domains-in-flight", type=int, default=32)
    run.add_argument("--no-render", action="store_true", help="disable headless-browser fallback")
    run.add_argument("--no-archive", action="store_true", help="disable Common Crawl fallback for blocked/down sites")
    run.add_argument("--project-to", type=int, default=25_000, help="project cost to N domains")
    args = ap.parse_args()

    domains = read_domains(args.input)
    if args.limit:
        domains = domains[: args.limit]
    out_dir = Path(args.out or f"runs/{time.strftime('%Y%m%d-%H%M%S')}")
    log(f"{len(domains)} domains -> {out_dir}")

    t0 = time.time()
    results, fetcher, renderer, cc = asyncio.run(
        scrape_all(domains, args.concurrency, args.domains_in_flight,
                   render=not args.no_render, archive=not args.no_archive))
    t_scrape = time.time() - t0

    # ---- LLM only for domains with case-study evidence
    todo = [(f"d{i:06d}", r) for i, r in enumerate(results) if r.status == "ok" and r.evidence]
    for r in results:
        if r.status == "no_case_studies":
            r.has_case_studies = False
    usage_total = {"input": 0, "output": 0, "cache_write": 0, "cache_read": 0}
    llm_errors = 0
    t1 = time.time()
    if args.llm != "none" and todo:
        load_dotenv()
        if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
            log("WARNING: no ANTHROPIC_API_KEY in env; the SDK will try other credential sources (ant auth login).")
        items = [(k, r.evidence) for k, r in todo]
        log(f"LLM stage ({args.llm}, {args.model}): {len(items)} of {len(results)} domains")
        if args.llm == "realtime":
            out = asyncio.run(llm.run_realtime(items, args.model, log=log))
        else:
            out = llm.run_batch(items, args.model, log=log)
        for k, r in todo:
            parsed, usage, err = out.get(k, (None, {}, "missing"))
            r.llm_usage = usage
            for key in usage_total:
                usage_total[key] += usage.get(key, 0)
            if err or parsed is None:
                llm_errors += 1
                r.notes.append(f"llm: {err}")
                continue
            r.has_case_studies = bool(parsed.get("has_case_studies"))
            r.companies = llm.to_companies(parsed, r.evidence)
            if not r.has_case_studies and not r.companies:
                r.status = "no_case_studies"
    elif args.llm == "none":
        # deterministic fallback: names guessed from case-study URL slugs
        for _, r in todo:
            r.has_case_studies = True
            r.companies = [{"name": n, "kind": "case_study", "url": ""} for n in r.slug_names]
    t_llm = time.time() - t1

    n = len(results)
    batch = args.llm == "batch"
    llm_cost = llm.cost(usage_total, args.model, batch=batch) if args.llm != "none" else 0.0
    ev_chars = sum(len(r.evidence) for _, r in todo)
    # If no LLM ran, estimate tokens from evidence size (~3.5 chars/token) + cached system prompt.
    est_usage = {
        "input": int(ev_chars / 3.5) + 60 * len(todo),
        "cache_read": 1000 * len(todo),
        "cache_write": 1000,
        "output": 250 * len(todo),
    }
    est_cost_rt = llm.cost(est_usage, args.model)
    statuses: dict[str, int] = {}
    for r in results:
        statuses[r.status] = statuses.get(r.status, 0) + 1
    scale = args.project_to / n if n else 0
    summary = {
        "domains": n,
        "statuses": statuses,
        "has_case_studies": sum(1 for r in results if r.has_case_studies),
        "companies_found": sum(len(r.companies) for r in results),
        "case_study_companies": sum(sum(c.get("kind") == "case_study" for c in r.companies) for r in results),
        "llm_calls": len(todo) if args.llm != "none" else 0,
        "llm_errors": llm_errors,
        "seconds": {"scrape": round(t_scrape, 1), "llm": round(t_llm, 1)},
        "http": {"requests": fetcher.stats.requests, "mb_downloaded": round(fetcher.stats.bytes / 1e6, 1),
                 "errors": fetcher.stats.errors, "by_kind": fetcher.stats.by_kind},
        "browser_renders": renderer.stats.by_kind if renderer else None,
        "domains_rendered": sum(1 for r in results if r.rendered),
        "common_crawl": cc.stats.by_kind if cc else None,
        "domains_from_archive": sum(1 for r in results if r.source != "live"),
        "avg_evidence_chars": round(ev_chars / len(todo)) if todo else 0,
        "llm": {"mode": args.llm, "model": args.model, "usage": usage_total, "cost_usd": round(llm_cost, 5)},
        "projection": {
            "to_domains": args.project_to,
            "llm_cost_usd": round(llm_cost * scale, 2) if args.llm != "none" else None,
            "estimated_llm_cost_usd_realtime": round(est_cost_rt * scale, 2),
            "estimated_llm_cost_usd_batch": round(est_cost_rt * scale / 2, 2),
            "http_requests": int(fetcher.stats.requests * scale),
            "gb_downloaded": round(fetcher.stats.bytes * scale / 1e9, 1),
        },
    }
    write_outputs(out_dir, results, summary)
    log(json.dumps(summary, indent=2))
    log(f"\nWrote {out_dir}/companies.csv, domains.csv, results.jsonl, summary.json")


if __name__ == "__main__":
    main()
