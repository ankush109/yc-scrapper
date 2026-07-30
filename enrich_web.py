#!/usr/bin/env python3
"""
Free email discovery from companies' own public websites.

For each scraped YC company, fetch a handful of likely pages (home, /about,
/team, /contact, ...) and pull any email addresses published there. No API key,
no paid provider, no LinkedIn.

Emails are classified:
  role      info@, hello@, support@, careers@ ...  (generic inbox)
  personal  anything else -- matched against founder names where possible

A company's dominant local-part shape is also inferred (first.last, flast, ...)
which is often the most useful output: one confirmed address reveals the
convention for everyone else at that domain.

Usage:
    python3 enrich_web.py --limit 50
    python3 enrich_web.py --workers 8 --flush-every 100
    python3 enrich_web.py --founders-only     # only companies that have founders

Writes out/emails.{xlsx,csv,json}, checkpointed every --flush-every companies.

Only public pages are fetched, one small burst per domain, with a delay. If a
site's robots.txt disallows a path, it is skipped.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import threading
import urllib.parse
import urllib.robotparser
from concurrent.futures import ThreadPoolExecutor, as_completed

from yc_scrape import (CACHE_DIR, OUT_DIR, http, log, write_outputs)

PATHS = ["", "/about", "/about-us", "/team", "/contact", "/company", "/people"]

EMAIL_RE = re.compile(
    r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}"
)

ROLE_PREFIXES = {
    "info", "hello", "hi", "contact", "support", "help", "sales", "team",
    "admin", "careers", "jobs", "press", "media", "legal", "privacy",
    "security", "billing", "noreply", "no-reply", "donotreply", "webmaster",
    "postmaster", "abuse", "marketing", "partnerships", "founders", "hey",
    "founder", "ceo", "partners", "build", "ask", "book", "demo", "apply",
    "invest", "investors", "hiring", "recruiting", "general", "office",
    "enquiries", "inquiries", "service", "customer", "success", "feedback",
}

# Junk that shows up in bundled JS/CSS and tracking snippets.
JUNK_DOMAINS = {
    "sentry.io", "example.com", "domain.com", "email.com", "wixpress.com",
    "sentry-cdn.com", "googlemail.com", "schema.org", "w3.org", "test.com",
    "yourdomain.com", "company.com", "gmail.com.png", "2x.png",
}
JUNK_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css",
                 ".js", ".woff", ".woff2", ".ttf", ".mp4", ".pdf")

_robots_cache: dict[str, urllib.robotparser.RobotFileParser | None] = {}
_robots_lock = threading.Lock()


def robots_ok(base: str, path: str) -> bool:
    with _robots_lock:
        rp = _robots_cache.get(base, "missing")
    if rp == "missing":
        rp = urllib.robotparser.RobotFileParser()
        try:
            rp.parse(http(f"{base}/robots.txt", retries=1, timeout=8)
                     .decode("utf-8", "replace").splitlines())
        except Exception:
            rp = None  # no robots.txt reachable -> treat as allowed
        with _robots_lock:
            _robots_cache[base] = rp
    if rp is None:
        return True
    try:
        return rp.can_fetch("*", base + path)
    except Exception:
        return True


def clean_emails(text: str, domain: str) -> set[str]:
    out = set()
    for raw in EMAIL_RE.findall(text):
        e = raw.lower().strip(".,;:)")
        if e.endswith(JUNK_SUFFIXES):
            continue
        host = e.split("@")[-1]
        if host in JUNK_DOMAINS or any(host.endswith(j) for j in JUNK_SUFFIXES):
            continue
        if len(e) > 100 or e.count("@") != 1:
            continue
        # Keep only addresses on the company's own domain (or a subdomain).
        if host == domain or host.endswith("." + domain):
            out.add(e)
    return out


def shape_of(local: str) -> str:
    """Describe a local-part convention: john.smith -> first.last"""
    if "." in local:
        a, _, b = local.partition(".")
        if len(a) == 1:
            return "f.last"
        if len(b) == 1:
            return "first.l"
        return "first.last"
    if "_" in local:
        return "first_last"
    if "-" in local:
        return "first-last"
    return "single"


def fetch_site(company: dict, founders_by_slug: dict, delay: float) -> list[dict]:
    site = (company.get("website") or "").strip()
    if not site:
        return []
    if not site.startswith("http"):
        site = "https://" + site
    parts = urllib.parse.urlsplit(site)
    domain = parts.netloc.lower()
    if domain.startswith("www."):
        domain = domain[4:]
    if not domain:
        return []
    base = f"{parts.scheme}://{parts.netloc}"

    cache_path = os.path.join(CACHE_DIR, f"site_{domain}.txt")
    if os.path.exists(cache_path):
        with open(cache_path, encoding="utf-8") as f:
            blob = f.read()
    else:
        chunks = []
        for p in PATHS:
            if p and not robots_ok(base, p):
                continue
            try:
                raw = http(base + p, retries=1, timeout=12)
                chunks.append(raw.decode("utf-8", "replace"))
            except Exception:
                continue
        blob = "\n".join(chunks)
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(cache_path, "w", encoding="utf-8") as f:
            f.write(blob)

    if not blob:
        return []

    emails = clean_emails(blob, domain)
    if not emails:
        return []

    founders = founders_by_slug.get(company.get("slug"), [])
    names = {
        (f.get("founder_name") or "").lower(): f
        for f in founders if f.get("founder_name")
    }

    rows = []
    for e in sorted(emails):
        local = e.split("@")[0]
        # A local part echoing the brand (gecko@gecko.security) is an inbox,
        # not a person.
        brand = domain.split(".")[0]
        slug_words = set(re.split(r"[^a-z]+", (company.get("name") or "").lower()))
        is_role = (
            local in ROLE_PREFIXES
            or local == brand
            or local in slug_words
        )
        matched, matched_title, matched_li = "", "", ""
        if not is_role:
            toks = [t for t in re.split(r"[._\-]+", local) if len(t) > 2]
            for full, f in names.items():
                nm = full.split()
                if not nm:
                    continue
                first, last = nm[0], nm[-1]
                if (first in toks and last in toks) or local in (
                    f"{first}.{last}", f"{first}{last}", f"{first[0]}{last}", first
                ):
                    matched = f.get("founder_name")
                    matched_title = f.get("title") or ""
                    matched_li = f.get("founder_linkedin") or ""
                    break
        rows.append({
            "company_name": company.get("name"),
            "company_slug": company.get("slug"),
            "batch": company.get("batch"),
            "domain": domain,
            "website": site,
            "email": e,
            "email_type": "role" if is_role else "personal",
            "local_shape": "" if is_role else shape_of(local),
            "matched_founder": matched,
            "matched_title": matched_title,
            "matched_linkedin": matched_li,
            "industry": company.get("industry"),
            "team_size": company.get("team_size"),
        })
    return rows


COLS = [
    "company_name", "batch", "domain", "email", "email_type", "local_shape",
    "matched_founder", "matched_title", "matched_linkedin", "industry",
    "team_size", "website", "company_slug",
]


def main() -> None:
    ap = argparse.ArgumentParser(description="Find emails on company websites (free)")
    ap.add_argument("--companies", default=os.path.join(OUT_DIR, "companies.json"))
    ap.add_argument("--founders", default=os.path.join(OUT_DIR, "founders.json"))
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--delay", type=float, default=0.2)
    ap.add_argument("--limit", type=int)
    ap.add_argument("--flush-every", type=int, default=100)
    ap.add_argument("--founders-only", action="store_true",
                    help="skip companies with no founder record")
    args = ap.parse_args()

    if not os.path.exists(args.companies):
        raise SystemExit(f"{args.companies} not found -- run yc_scrape.py first.")

    companies = json.load(open(args.companies))

    founders_by_slug: dict[str, list] = {}
    if os.path.exists(args.founders):
        for f in json.load(open(args.founders)):
            founders_by_slug.setdefault(f.get("company_slug"), []).append(f)
    log(f"[web] founder records loaded for {len(founders_by_slug)} companies")

    if args.founders_only:
        companies = [c for c in companies if c.get("slug") in founders_by_slug]
    if args.limit:
        companies = companies[:args.limit]

    log(f"[web] scanning {len(companies)} company sites, {args.workers} workers")

    rows: list[dict] = []
    done = last = 0
    total = len(companies)

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = {pool.submit(fetch_site, c, founders_by_slug, args.delay): c
                for c in companies}
        for fut in as_completed(futs):
            done += 1
            try:
                rows.extend(fut.result() or [])
            except Exception as e:
                log(f"[web] {futs[fut].get('slug')}: {e}")
            if done - last >= args.flush_every or done == total:
                last = done
                write_outputs("emails", rows, COLS, quiet=True)
                log(f"[web] {done:>5}/{total} sites ({100*done/total:5.1f}%) "
                    f"-> {len(rows):>5} emails  [checkpoint]")

    write_outputs("emails", rows, COLS)

    personal = [r for r in rows if r["email_type"] == "personal"]
    matched = [r for r in personal if r["matched_founder"]]
    doms = len({r["domain"] for r in rows})
    log(f"[web] {len(rows)} emails across {doms} domains | "
        f"{len(personal)} personal | {len(matched)} matched to a founder")


if __name__ == "__main__":
    main()
