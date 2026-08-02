#!/usr/bin/env python3
"""
Rebuild the employee sheet from cache. Touches nothing on LinkedIn.

A run that dies between checkpoints loses every profile scraped since the last
flush - the work was done and cached, it just never reached a sheet. This
recovers it:

  out/company_employees.json  rows already flushed, with their company context
  cache_linkedin/*.json       every profile ever scraped, keyed by /in/ slug

Rows in the json are authoritative. A cached profile with no row is matched to
a company by looking for that company's name in the person's headline - the
scrape used a company-scoped People tab, so the employer is nearly always
written there.

    python3 rebuild_from_cache.py            # report only
    python3 rebuild_from_cache.py --write    # rewrite the sheet
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
from collections import Counter

from yc_scrape import OUT_DIR, log, write_outputs
from enrich_employees import COLS, row_of
from email_finder import domain_of


EXTRA_COMPANIES = ["Airbnb"]


def load_rows() -> list[dict]:
    path = os.path.join(OUT_DIR, "company_employees.json")
    return json.load(open(path)) if os.path.exists(path) else []


def load_cache() -> dict[str, dict]:
    out = {}
    for f in glob.glob("cache_linkedin/*.json"):
        try:
            d = json.load(open(f))
        except json.JSONDecodeError:
            continue
        slug = os.path.basename(f)[:-len(".json")]
        if d.get("name"):
            out[slug] = d
    return out


def slug_of_url(url: str) -> str:
    m = re.search(r"/in/([^/?#]+)", url or "")
    return (m.group(1).lower() if m else "").strip()


def company_from_headline(headline: str, companies: dict) -> dict | None:
    """
    Match a profile to one of the companies this run touched.

    Cheap and reliable here because the People tab was company-scoped: the
    person's headline nearly always names the employer we searched under.
    """
    h = (headline or "").lower()
    best = None
    for name, c in companies.items():
        token = name.lower()
        # Require "at X" / "@X" so an "Ex-Stripe" or "ex-Microsoft" mention
        # does not file someone under a company they have left.
        if token and re.search(rf"(?:\bat\s+|@\s?){re.escape(token)}\b", h):
            # Prefer the longest match, so "Stripe" doesn't win over a longer
            # company name that happens to contain it.
            if best is None or len(token) > len(best[0]):
                best = (token, c)
    return best[1] if best else None


def main() -> None:
    ap = argparse.ArgumentParser(description="Rebuild the sheet from cache.")
    ap.add_argument("--write", action="store_true", help="rewrite the output sheet")
    args = ap.parse_args()

    rows = load_rows()
    cache = load_cache()

    have = {slug_of_url(r.get("employee_linkedin") or "") for r in rows}
    have.discard("")

    # Company context can only come from rows we already have.
    companies: dict[str, dict] = {}
    for r in rows:
        n = r.get("company_name")
        if n and n not in companies:
            companies[n] = {
                "name": n, "slug": r.get("company_slug"), "batch": r.get("batch"),
                "status": r.get("status"), "team_size": r.get("team_size"),
                "website": r.get("company_website"), "linkedin_url": r.get("company_linkedin"),
                "_domain": r.get("company_domain"), "_domain_source": r.get("domain_source"),
            }

    # A company whose rows never got flushed has no context in the sheet at
    # all, so its cached profiles would be unmatchable. Pull those from the
    # domain directory instead.
    directory = {}
    dpath = os.path.join(OUT_DIR, "company_domains.json")
    if os.path.exists(dpath):
        for d in json.load(open(dpath)):
            if d.get("name"):
                directory[d["name"]] = d
    for extra in EXTRA_COMPANIES:
        if extra in companies or extra not in directory:
            continue
        d = directory[extra]
        companies[extra] = {
            "name": extra, "slug": d.get("slug"), "batch": d.get("batch"),
            "status": d.get("status"), "team_size": d.get("team_size"),
            "website": d.get("website"), "linkedin_url": "",
            "_domain": d.get("mail_domain"), "_domain_source": d.get("source"),
        }
        log(f"[rebuild] added {extra} from the domain directory (no rows were flushed)")

    log(f"[rebuild] {len(rows)} rows already in the sheet "
        f"({len(companies)} companies)")
    log(f"[rebuild] {len(cache)} profiles in cache, {len(have)} of them already rowed")

    recovered, orphaned = [], []
    ranks = Counter(r["company_name"] for r in rows)

    for slug, prof in sorted(cache.items()):
        if slug in have:
            continue
        company = company_from_headline(prof.get("headline"), companies)
        if not company:
            orphaned.append((slug, prof.get("headline", "")[:60]))
            continue
        ranks[company["name"]] += 1
        found = {"url": prof.get("url"), "name": prof.get("name"),
                 "headline": prof.get("headline")}
        recovered.append(
            row_of(company, found, ranks[company["name"]], prof,
                   prof.get("_status", "cached"), "recovered_from_cache"))

    log(f"[rebuild] recovered {len(recovered)} profiles that never reached a sheet")
    if orphaned:
        log(f"[rebuild] {len(orphaned)} cached profiles could not be matched to a company:")
        for s, h in orphaned[:10]:
            log(f"           {s[:32]:34} {h}")

    merged = rows + recovered
    log(f"[rebuild] total {len(merged)} rows | "
        f"per company: {dict(Counter(r['company_name'] for r in merged))}")
    log(f"[rebuild] tiers: {dict(Counter(r.get('email_confidence') or 'none' for r in merged))}")

    if args.write:
        write_outputs("company_employees", merged, COLS)
        verified = [r for r in merged if r.get("email_confidence") == "verified" and r.get("email")]
        write_outputs("company_employees_verified", verified, COLS)
        log(f"[rebuild] wrote {len(merged)} rows ({len(verified)} verified)")
    else:
        log("[rebuild] dry run -- pass --write to rewrite the sheet")


if __name__ == "__main__":
    main()
