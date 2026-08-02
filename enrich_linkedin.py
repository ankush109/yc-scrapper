#!/usr/bin/env python3
"""
LinkedIn profile enrichment for YC founders.

Reads out/founders.json (from `yc_scrape.py --founders`), takes each founder's
`founder_linkedin` URL, and scrapes the profile behind it with the
linkedin_scraper package: current title/employer, full experience and education
history, about text, open-to-work flag, and whatever the person chose to publish
in their contact-info panel.

Unlike the rest of this repo, this stage is NOT stdlib-only and NOT free of
consequences for your accounts:

    pip3 install -r requirements-linkedin.txt
    playwright install chromium
    python3 create_linkedin_session.py       # manual login, once

LinkedIn's User Agreement prohibits automated scraping, and their anti-bot layer
responds to volume: expect checkpoints, CAPTCHAs, and eventually account
restriction. Use a throwaway account, keep --delay high, and treat a checkpoint
as a stop signal rather than something to retry through -- this script aborts
the run the moment it sees one instead of hammering.

Usage:
    python3 enrich_linkedin.py --limit 5                 # sanity check
    python3 enrich_linkedin.py --delay 12 --headed       # watch it work
    python3 enrich_linkedin.py --batch "Winter 2025"     # subset by YC batch

Writes out/linkedin_people.{xlsx,csv,json}, checkpointed every --flush-every
profiles. Every scraped profile is cached to cache_linkedin/, so reruns are
free and an aborted run resumes where it stopped.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import sys
import time

from yc_scrape import HERE, OUT_DIR, log, write_outputs

try:
    from linkedin_scraper import BrowserManager, PersonScraper
except ImportError:
    raise SystemExit(
        "linkedin_scraper is not installed.\n"
        "  pip3 install -r requirements-linkedin.txt\n"
        "  playwright install chromium"
    )

LI_CACHE = os.path.join(HERE, "cache_linkedin")
SESSION = os.path.join(HERE, "linkedin_session.json")

SLUG_RE = re.compile(r"linkedin\.com/in/([^/?#\s]+)", re.I)

# Phrases LinkedIn's anti-bot layer produces. PersonScraper wraps every failure
# in ScrapingError, so the original exception type is gone by the time it
# surfaces -- the message is all we have to tell "this profile is odd" apart
# from "stop, the session has been flagged".
FATAL = (
    "checkpoint", "captcha", "authwall", "rate limit",
    "not logged in", "authentication",
)


def slug_of(url: str) -> str | None:
    """Extract the /in/<slug> handle. YC's data has stray whitespace in it."""
    m = SLUG_RE.search((url or "").strip())
    if not m:
        return None
    return m.group(1).strip().lower() or None


def profile_url(slug: str) -> str:
    return f"https://www.linkedin.com/in/{slug}/"


def cache_path(slug: str) -> str:
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in slug)[:180]
    return os.path.join(LI_CACHE, f"{safe}.json")


def cache_get(slug: str) -> dict | None:
    path = cache_path(slug)
    if not os.path.exists(path):
        return None
    try:
        return json.load(open(path))
    except json.JSONDecodeError:
        return None


def cache_put(slug: str, data: dict) -> None:
    os.makedirs(LI_CACHE, exist_ok=True)
    tmp = cache_path(slug) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, cache_path(slug))


COLS = [
    "company_name", "company_slug", "batch", "status", "team_size",
    "founder_name", "yc_title", "founder_linkedin",
    "li_name", "li_location", "li_open_to_work",
    "li_current_title", "li_current_company", "li_about",
    "li_email", "li_websites", "li_twitter", "li_phone",
    "li_experience_count", "li_experiences",
    "li_education_count", "li_educations",
    "li_accomplishments", "li_interests",
    "company_website", "company_linkedin", "scrape_status", "scraped_at",
]


def contact(person: dict, kind: str) -> str:
    """Join every contact-info entry of one type."""
    vals = [c.get("value") for c in person.get("contacts") or []
            if (c.get("type") or "").lower() == kind and c.get("value")]
    return ", ".join(dict.fromkeys(vals))


def summarise_experiences(exps: list[dict]) -> str:
    out = []
    for e in exps:
        head = " @ ".join(x for x in (e.get("position_title"),
                                      e.get("institution_name")) if x)
        span = " - ".join(x for x in (e.get("from_date"), e.get("to_date")) if x)
        if head or span:
            out.append(head + (f" ({span})" if span else ""))
    return " | ".join(out)


def summarise_educations(eds: list[dict]) -> str:
    out = []
    for e in eds:
        head = " - ".join(x for x in (e.get("institution_name"),
                                      e.get("degree")) if x)
        span = " - ".join(x for x in (e.get("from_date"), e.get("to_date")) if x)
        if head or span:
            out.append(head + (f" ({span})" if span else ""))
    return " | ".join(out)


def row_of(f: dict, person: dict | None, status: str) -> dict:
    p = person or {}
    exps = p.get("experiences") or []
    eds = p.get("educations") or []
    current = exps[0] if exps else {}
    return {
        "company_name": f.get("company_name"),
        "company_slug": f.get("company_slug"),
        "batch": f.get("batch"),
        "status": f.get("status"),
        "team_size": f.get("team_size"),
        "founder_name": f.get("founder_name"),
        "yc_title": f.get("title"),
        "founder_linkedin": f.get("_url"),
        "li_name": p.get("name"),
        "li_location": p.get("location"),
        "li_open_to_work": p.get("open_to_work"),
        "li_current_title": current.get("position_title"),
        "li_current_company": current.get("institution_name"),
        "li_about": p.get("about"),
        "li_email": contact(p, "email"),
        "li_websites": contact(p, "website"),
        "li_twitter": contact(p, "twitter"),
        "li_phone": contact(p, "phone"),
        "li_experience_count": len(exps),
        "li_experiences": summarise_experiences(exps),
        "li_education_count": len(eds),
        "li_educations": summarise_educations(eds),
        "li_accomplishments": " | ".join(
            " - ".join(x for x in (a.get("category"), a.get("title")) if x)
            for a in p.get("accomplishments") or []),
        "li_interests": ", ".join(
            i.get("name") for i in p.get("interests") or [] if i.get("name")),
        "company_website": f.get("company_website"),
        "company_linkedin": f.get("company_linkedin"),
        "scrape_status": status,
        "scraped_at": p.get("_scraped_at", ""),
    }


def load_targets(path: str, batches: list[str], limit: int | None) -> list[dict]:
    """Founders carrying a usable /in/ URL, deduped by profile slug."""
    if not os.path.exists(path):
        raise SystemExit(
            f"{path} not found -- run `python3 yc_scrape.py --founders` first.")

    founders = json.load(open(path))
    wanted = {b.lower() for b in batches}

    seen, targets = set(), []
    for f in founders:
        if wanted and (f.get("batch") or "").lower() not in wanted:
            continue
        slug = slug_of(f.get("founder_linkedin"))
        if not slug or slug in seen:
            continue
        seen.add(slug)
        f = dict(f)
        f["_slug"], f["_url"] = slug, profile_url(slug)
        targets.append(f)

    return targets[:limit] if limit else targets


async def run(args: argparse.Namespace) -> None:
    targets = load_targets(args.founders, args.batch, args.limit)
    if not targets:
        raise SystemExit("No founders with a LinkedIn URL matched.")

    cached = sum(1 for t in targets if cache_get(t["_slug"]))
    todo = len(targets) - (0 if args.refresh else cached)
    log(f"[linkedin] {len(targets)} founder profiles "
        f"({cached} cached, {todo} to fetch, ~{args.delay:.0f}s apart "
        f"-> ~{todo * args.delay / 60:.0f} min)")

    if todo and not os.path.exists(args.session):
        raise SystemExit(
            f"No session file at {args.session}.\n"
            "Log in manually once to create it:\n"
            "  python3 create_linkedin_session.py")

    rows: list[dict] = []
    fetched = fails = streak = 0
    stopped: str | None = None
    browser = scraper = None

    try:
        for i, f in enumerate(targets, 1):
            slug = f["_slug"]

            person = None if args.refresh else cache_get(slug)
            if person is not None:
                rows.append(row_of(f, person, person.get("_status", "cached")))
                continue

            # Browser starts lazily, so a fully cached rerun never launches one.
            if browser is None:
                browser = await BrowserManager(headless=not args.headed).__aenter__()
                await browser.load_session(args.session)
                scraper = PersonScraper(browser.page)
                log(f"[linkedin] session loaded from {args.session}")
            elif fetched:
                await asyncio.sleep(args.delay * random.uniform(0.6, 1.4))

            fetched += 1
            try:
                person = (await scraper.scrape(f["_url"])).to_dict()
                person["_scraped_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                person["_status"] = "ok"
                cache_put(slug, person)
                rows.append(row_of(f, person, "ok"))
                streak = 0
            except Exception as e:
                fails += 1
                streak += 1
                msg = str(e)
                blob = f"{msg} {getattr(browser.page, 'url', '')}".lower()

                if any(w in blob for w in FATAL):
                    stopped = msg
                    rows.append(row_of(f, None, f"blocked: {msg[:120]}"))
                    break

                log(f"[linkedin] {slug}: {msg[:160]}")
                rows.append(row_of(f, None, f"failed: {msg[:120]}"))
                if streak >= args.max_failures:
                    stopped = f"{streak} consecutive failures"
                    break
                continue

            if fetched % args.flush_every == 0:
                write_outputs("linkedin_people", rows, COLS, quiet=True)
                log(f"[linkedin] {i:>4}/{len(targets)} | {fetched} fetched "
                    f"({fails} failed) | {len(rows)} rows  [checkpoint]")

    except KeyboardInterrupt:
        stopped = "interrupted"
    finally:
        if browser is not None:
            await browser.__aexit__(None, None, None)

    write_outputs("linkedin_people", rows, COLS)

    ok = sum(1 for r in rows if r["scrape_status"] in ("ok", "cached"))
    log(f"[linkedin] {len(rows)} rows | {ok} profiles | "
        f"{sum(1 for r in rows if r['li_email'])} with an email | "
        f"{sum(1 for r in rows if r['li_open_to_work'])} open to work")
    if stopped:
        log(f"[linkedin] STOPPED EARLY: {stopped}")
        log("[linkedin] Progress is cached -- rerun to resume, but if LinkedIn "
            "flagged the session, wait it out first.")
        sys.exit(1)


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Enrich YC founders with their LinkedIn profiles")
    ap.add_argument("--founders", default=os.path.join(OUT_DIR, "founders.json"))
    ap.add_argument("--session", default=SESSION,
                    help="Playwright storage-state file from a manual login")
    ap.add_argument("--batch", action="append", default=[],
                    help="only this YC batch, repeatable (e.g. --batch 'Winter 2025')")
    ap.add_argument("--limit", type=int, help="only process first N founders")
    ap.add_argument("--delay", type=float, default=8.0,
                    help="seconds between profiles, jittered +/-40%% (default 8)")
    ap.add_argument("--max-failures", type=int, default=5,
                    help="abort after N consecutive failures (default 5)")
    ap.add_argument("--flush-every", type=int, default=10)
    ap.add_argument("--headed", action="store_true",
                    help="show the browser window (useful for debugging)")
    ap.add_argument("--refresh", action="store_true",
                    help="ignore cache_linkedin/ and refetch everything")
    args = ap.parse_args()

    asyncio.run(run(args))


if __name__ == "__main__":
    main()
