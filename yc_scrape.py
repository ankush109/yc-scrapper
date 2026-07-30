#!/usr/bin/env python3
"""
YC company directory scraper.

Two stages:
  1. Enumerate every company from the Algolia index that powers
     ycombinator.com/companies (~6.1k companies).
  2. Optionally fetch each company's public detail page and pull the
     founder records YC publishes there (name, title, bio, LinkedIn URL).

Zero third-party dependencies -- stdlib only.

Usage:
    python3 yc_scrape.py                          # companies only
    python3 yc_scrape.py --founders               # + founder records
    python3 yc_scrape.py --founders --batch "Winter 2024"
    python3 yc_scrape.py --founders --workers 8 --delay 0.4

Output lands in ./out:
    companies.json / companies.csv
    founders.json  / founders.csv   (with --founders)

Detail pages are cached under ./cache so re-runs and interrupted runs are
cheap. Delete ./cache to force a refetch.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import html
import json
import os
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

BASE = "https://www.ycombinator.com"
DIRECTORY_URL = f"{BASE}/companies"
ALGOLIA_APP = "45BWZJ1SGC"
ALGOLIA_HOST = "https://45bwzj1sgc-dsn.algolia.net/1/indexes/*/queries"
INDEX = "YCCompany_production"

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "out")
CACHE_DIR = os.path.join(HERE, "cache")

_print_lock = threading.Lock()


def log(msg: str) -> None:
    with _print_lock:
        print(msg, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

def http(url: str, *, data: bytes | None = None, headers: dict | None = None,
         retries: int = 4, timeout: int = 30) -> bytes:
    """GET/POST with exponential backoff. Handles gzip and 429/5xx retries."""
    hdrs = {"User-Agent": UA, "Accept-Encoding": "gzip"}
    if headers:
        hdrs.update(headers)

    last = None
    for attempt in range(retries):
        req = urllib.request.Request(url, data=data, headers=hdrs,
                                     method="POST" if data else "GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return raw
        except urllib.error.HTTPError as e:
            last = e
            # 404 is a real answer, not a transient failure -- don't burn retries.
            if e.code == 404:
                raise
            if e.code not in (408, 425, 429, 500, 502, 503, 504):
                raise
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = e

        if attempt < retries - 1:
            sleep = (2 ** attempt) + random.uniform(0, 0.5)
            time.sleep(sleep)

    raise RuntimeError(f"GET {url} failed after {retries} attempts: {last}")


# --------------------------------------------------------------------------
# Stage 1 -- enumerate companies via Algolia
# --------------------------------------------------------------------------

def fetch_algolia_key() -> str:
    """
    The public search key is injected server-side into window.AlgoliaOpts and
    is rotated periodically, so read it live instead of hardcoding it.
    """
    page = http(DIRECTORY_URL).decode("utf-8", "replace")
    m = re.search(r"AlgoliaOpts\s*=\s*(\{.*?\})\s*;", page, re.S)
    if not m:
        raise RuntimeError(
            "Could not find window.AlgoliaOpts on the directory page. "
            "YC likely changed their frontend -- re-inspect /companies."
        )
    opts = json.loads(html.unescape(m.group(1)))
    key = opts.get("key")
    if not key:
        raise RuntimeError(f"AlgoliaOpts had no 'key': {opts}")
    log(f"[algolia] app={opts.get('app', ALGOLIA_APP)} key={key[:12]}...")
    return key


def algolia(key: str, params: str) -> dict:
    body = json.dumps({"requests": [{"indexName": INDEX, "params": params}]}).encode()
    raw = http(
        ALGOLIA_HOST,
        data=body,
        headers={
            "x-algolia-application-id": ALGOLIA_APP,
            "x-algolia-api-key": key,
            "Content-Type": "application/json",
        },
    )
    return json.loads(raw)["results"][0]


FACETS = ["batch", "industry", "subindustry", "tags", "regions", "status", "stage"]


def list_facets(key: str, names: list[str] | None = None) -> dict[str, dict[str, int]]:
    names = names or FACETS
    q = urllib.parse.quote(json.dumps(names))
    res = algolia(key, f"query=&hitsPerPage=0&facets={q}&maxValuesPerFacet=1000")
    return res.get("facets", {})


def build_filters(sel: dict[str, list[str]]) -> list[list[str]]:
    """
    Algolia facetFilters semantics: outer list = AND, inner list = OR.
    So --industry B2B --tag AI --tag SaaS  =>  B2B AND (AI OR SaaS).
    """
    groups = []
    for facet, values in sel.items():
        if values:
            groups.append([f"{facet}:{v}" for v in values])
    return groups


def fetch_companies(key: str, sel: dict[str, list[str]]) -> list[dict]:
    """
    Algolia caps pagination at ~1000 hits per query and the index holds ~6.1k
    companies, so shard by batch (largest batch is <400) and page within each
    shard. Any user-supplied facet filters are ANDed onto every shard query.
    """
    base = build_filters({k: v for k, v in sel.items() if k != "batch"})

    batches = list_facets(key, ["batch"]).get("batch", {})
    wanted = sel.get("batch") or []
    if wanted:
        unknown = [b for b in wanted if b not in batches]
        if unknown:
            raise SystemExit(
                f"Unknown batch(es): {unknown}. Try --list-facets."
            )
        batches = {b: batches[b] for b in wanted}

    if base:
        log(f"[companies] filters: {base}")
    log(f"[companies] scanning {len(batches)} batches")

    seen: set = set()
    out: list[dict] = []
    for name in sorted(batches):
        got = 0
        page = 0
        while True:
            ff = urllib.parse.quote(json.dumps(base + [[f"batch:{name}"]]))
            res = algolia(key, f"query=&hitsPerPage=1000&page={page}&facetFilters={ff}")
            hits = res.get("hits", [])
            for h in hits:
                oid = h.get("objectID") or h.get("id")
                if oid in seen:
                    continue
                seen.add(oid)
                out.append(h)
                got += 1
            page += 1
            if page >= res.get("nbPages", 0) or not hits:
                break
        if got:
            log(f"[companies] {name:<14} {got:>4}")

    log(f"[companies] total unique: {len(out)}")
    return out


# --------------------------------------------------------------------------
# Stage 2 -- founder records from public company pages
# --------------------------------------------------------------------------

DATA_PAGE_RE = re.compile(r'data-page="(.*?)"\s*>', re.S)


def parse_company_page(html_text: str) -> dict | None:
    """Company pages are Inertia.js -- full props live in a data-page attribute."""
    m = DATA_PAGE_RE.search(html_text)
    if not m:
        return None
    try:
        return json.loads(html.unescape(m.group(1))).get("props", {})
    except json.JSONDecodeError:
        return None


def fetch_company_page(slug: str, delay: float) -> dict | None:
    cache_path = os.path.join(CACHE_DIR, f"{slug}.html")
    if os.path.exists(cache_path):
        with open(cache_path, encoding="utf-8") as f:
            return parse_company_page(f.read())

    if delay:
        time.sleep(delay + random.uniform(0, delay))
    try:
        text = http(f"{BASE}/companies/{slug}").decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        log(f"[founders] {slug}: HTTP {e.code}")
        return None
    except Exception as e:
        log(f"[founders] {slug}: {e}")
        return None

    with open(cache_path, "w", encoding="utf-8") as f:
        f.write(text)
    return parse_company_page(text)


def extract_founders(company: dict, props: dict) -> list[dict]:
    co = props.get("company") or {}
    rows = []
    for f in co.get("founders") or []:
        rows.append({
            "company_name": company.get("name"),
            "company_slug": company.get("slug"),
            "batch": company.get("batch"),
            "company_website": company.get("website"),
            "company_linkedin": co.get("linkedin_url"),
            "team_size": company.get("team_size"),
            "status": company.get("status"),
            "founder_name": f.get("full_name"),
            "title": f.get("title"),
            "founder_linkedin": f.get("linkedin_url"),
            "founder_twitter": f.get("twitter_url"),
            "bio": (f.get("founder_bio") or "").strip(),
        })
    return rows


def fetch_all_founders(companies: list[dict], workers: int, delay: float,
                       flush_every: int = 100) -> list[dict]:
    """
    Crawl company pages and checkpoint to disk every `flush_every` companies,
    so a long run leaves a usable spreadsheet even if it's interrupted.
    """
    os.makedirs(CACHE_DIR, exist_ok=True)
    rows: list[dict] = []
    done = 0
    last_flush = 0
    total = len(companies)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(fetch_company_page, c["slug"], delay): c
            for c in companies if c.get("slug")
        }
        for fut in as_completed(futures):
            company = futures[fut]
            done += 1
            try:
                props = fut.result()
            except Exception as e:
                log(f"[founders] {company.get('slug')}: {e}")
                props = None
            if props:
                rows.extend(extract_founders(company, props))

            if done - last_flush >= flush_every or done == total:
                last_flush = done
                write_outputs("founders", rows, FOUNDER_COLS, quiet=True)
                pct = 100 * done / total
                log(f"[founders] {done:>5}/{total} companies ({pct:5.1f}%) "
                    f"-> {len(rows):>5} founders  [checkpoint written]")

    return rows


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------

COMPANY_COLS = [
    "id", "name", "slug", "batch", "status", "stage", "team_size",
    "website", "all_locations", "regions", "industry", "subindustry",
    "tags", "isHiring", "top_company", "one_liner", "long_description",
]

FOUNDER_COLS = [
    "company_name", "company_slug", "batch", "founder_name", "title",
    "founder_linkedin", "founder_twitter", "company_linkedin",
    "company_website", "team_size", "status", "bio",
]

# Excel caps a single cell at 32767 chars; long_description/bio can exceed it.
XLSX_CELL_LIMIT = 32000

# XLSX forbids most C0 control chars. YC bios/descriptions carry stray \x0b and
# \x0c, which openpyxl rejects outright -- strip them, keeping tab/newline/CR.
ILLEGAL_XLSX = re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x1F]")


def clean_cell(v):
    if isinstance(v, str):
        v = ILLEGAL_XLSX.sub("", v)
        if len(v) > XLSX_CELL_LIMIT:
            v = v[:XLSX_CELL_LIMIT] + "...[truncated]"
    return v


def _flat(r: dict) -> dict:
    return {
        k: (", ".join(map(str, v)) if isinstance(v, list) else v)
        for k, v in r.items()
    }


def write_xlsx(path: str, rows: list[dict], cols: list[str]) -> None:
    """
    Streaming (write_only) build. The normal openpyxl model holds every cell
    object in memory, which OOM-kills on 6k+ rows carrying long descriptions.
    """
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.dimensions import ColumnDimension

    wb = Workbook(write_only=True)
    ws = wb.create_sheet(os.path.splitext(os.path.basename(path))[0][:31])

    # Widths must be set before rows are streamed out.
    sample = [_flat(r) for r in rows[:300]]
    for i, col in enumerate(cols, 1):
        longest = max([len(col)] + [len(str(s.get(col) or "")) for s in sample])
        letter = get_column_letter(i)
        ws.column_dimensions[letter] = ColumnDimension(
            ws, index=letter, width=min(max(longest + 2, 10), 55))

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{len(rows) + 1}"

    head = []
    for c in cols:
        cell = WriteOnlyCell(ws, value=c)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="2F5496")
        head.append(cell)
    ws.append(head)

    for r in rows:
        f = _flat(r)
        ws.append([clean_cell(f.get(k)) for k in cols])

    wb.save(path)


def write_outputs(name: str, rows: list[dict], cols: list[str],
                  quiet: bool = False) -> None:
    os.makedirs(OUT_DIR, exist_ok=True)

    json_path = os.path.join(OUT_DIR, f"{name}.json")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=1, ensure_ascii=False)

    csv_path = os.path.join(OUT_DIR, f"{name}.csv")
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(_flat(r))

    xlsx_path = os.path.join(OUT_DIR, f"{name}.xlsx")
    # Write to a temp file first so an interrupted checkpoint can't leave a
    # half-written workbook that Excel refuses to open.
    tmp = xlsx_path + ".tmp"
    write_xlsx(tmp, rows, cols)
    os.replace(tmp, xlsx_path)

    if not quiet:
        log(f"[write] {len(rows):>5} rows -> {name}.xlsx / .csv / .json")


# --------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(description="Scrape the YC company directory.")
    ap.add_argument("--founders", action="store_true",
                    help="also fetch each company's public page for founder records")
    ap.add_argument("--batch", action="append", default=[],
                    help='batch, repeatable, e.g. --batch "Winter 2024"')
    ap.add_argument("--industry", action="append", default=[],
                    help="industry, repeatable (B2B, Fintech, Healthcare, ...)")
    ap.add_argument("--tag", action="append", default=[],
                    help='tag, repeatable (AI, SaaS, "Developer Tools", ...)')
    ap.add_argument("--region", action="append", default=[],
                    help="region, repeatable")
    ap.add_argument("--status", action="append", default=[],
                    help="status, repeatable (Active, Acquired, Public, Inactive)")
    ap.add_argument("--workers", type=int, default=5,
                    help="concurrent detail-page fetches (default 5)")
    ap.add_argument("--delay", type=float, default=0.3,
                    help="base per-request delay in seconds (default 0.3)")
    ap.add_argument("--flush-every", type=int, default=100,
                    help="write the spreadsheet every N companies (default 100)")
    ap.add_argument("--list-facets", action="store_true",
                    help="print every filterable facet value with counts, then exit")
    args = ap.parse_args()

    key = fetch_algolia_key()

    if args.list_facets:
        for facet, values in list_facets(key).items():
            print(f"\n=== {facet} ({len(values)} values) ===")
            for v, n in sorted(values.items(), key=lambda x: -x[1]):
                print(f"{n:>6}  {v}")
        return

    sel = {
        "batch": args.batch,
        "industry": args.industry,
        "tags": args.tag,
        "regions": args.region,
        "status": args.status,
    }
    companies = fetch_companies(key, sel)
    if not companies:
        raise SystemExit("No companies matched those filters. Try --list-facets.")
    write_outputs("companies", companies, COMPANY_COLS)

    if args.founders:
        rows = fetch_all_founders(companies, args.workers, args.delay,
                                  args.flush_every)
        write_outputs("founders", rows, FOUNDER_COLS)


if __name__ == "__main__":
    main()
