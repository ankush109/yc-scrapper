#!/usr/bin/env python3
"""
LinkedIn employee enrichment for YC companies.

Where enrich_linkedin.py follows the founder URLs YC already publishes, this
stage finds *employees* -- people YC never listed. For each company it opens
the company's LinkedIn People tab, takes the first N people LinkedIn says work
there, then scrapes each of those profiles in full.

    company_details.json -> /company/<slug>/people/ -> N profile URLs
                         -> PersonScraper on each   -> out/company_employees.xlsx

Setup is the same as enrich_linkedin.py:

    pip3 install -r requirements-linkedin.txt
    playwright install chromium
    python3 create_linkedin_session.py       # manual login, once

Read the warning in enrich_linkedin.py -- it applies here and then some. This
stage costs one page load per company *plus* ~13 per employee, so at the
default 5 employees that is ~66 page loads per company. Company People tabs are
also a more bot-sensitive surface than public profiles. Keep --limit small,
keep --delay high, and treat a checkpoint as a stop signal.

Usage:
    python3 enrich_employees.py --limit 5                    # 5 companies, sanity check
    python3 enrich_employees.py --limit 5 --no-profiles      # names/headlines only, fast
    python3 enrich_employees.py --batch "Winter 2025" --per-company 5
    python3 enrich_employees.py --limit 10 --delay 12 --headed

Writes out/company_employees.{xlsx,csv,json}, checkpointed every --flush-every
profiles. Profiles share cache_linkedin/ with enrich_linkedin.py, so a founder
already scraped there is free here.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import Counter
import os
import random
import re
import sys
import time

from yc_scrape import OUT_DIR, log, write_outputs

# Reuse the founder stage's cache, contact/summary helpers and abort rules so
# the two stages can't drift apart.
from enrich_linkedin import (
    FATAL,
    SESSION,
    cache_get,
    cache_put,
    contact,
    profile_url,
    slug_of,
    summarise_educations,
    summarise_experiences,
)

import email_finder
import portfolio_scan
from role_filter import classify
from run_log import RunLog
from pacing import Pacer
from email_patterns import load_store, learn, save_store

try:
    from linkedin_scraper import (
        BrowserManager, PersonScraper, PeopleSearchScraper, LeadScraper,
    )
    from linkedin_scraper.scrapers.lead import split_name
except ImportError as e:
    raise SystemExit(
        f"{e}\n"
        "linkedin_scraper is missing or too old (PeopleSearchScraper was added\n"
        "in the local checkout at ~/Documents/personal/linkedin_scraper).\n"
        "  pip3 install -r requirements-linkedin.txt\n"
        "  playwright install chromium"
    )

LOGGED_OUT_NAMES = {"Sign Up", "Join LinkedIn", "Unknown", ""}
LOGGED_OUT_HEADLINES = {"Join LinkedIn", "Sign Up"}

COMPANY_RE = re.compile(r"linkedin\.com/company/([^/?#\s]+)", re.I)

COLS = [
    "company_name", "company_slug", "batch", "status", "team_size",
    "company_website", "company_domain", "domain_source", "company_linkedin",
    "employee_rank", "source",
    "name", "first_name", "last_name", "headline", "role_family", "location",
    "about", "employee_linkedin",
    # the point of the whole exercise
    "email", "email_source", "email_confidence", "email_pattern",
    "email_candidates_tried",
    "x_handle", "portfolio_urls", "websites", "featured_docs", "featured_images",
    # fallback profile info when there's no email to act on
    "years_experience", "num_companies", "companies", "description",
    "scrape_status", "scraped_at",
]


def company_slug_of(url: str) -> str | None:
    """
    Extract the /company/<slug> handle.

    YC's linkedin_url column is not clean: some rows hold /posts/ links or a
    bare numeric company id. Numeric ids work fine as slugs; anything that
    isn't a /company/ URL is unusable here.
    """
    m = COMPANY_RE.search((url or "").strip())
    if not m:
        return None
    return m.group(1).strip().lower() or None


def row_of(company: dict, found: dict, rank: int,
           lead: dict | None, status: str, source: str) -> dict:
    """Flatten one employee into a sheet row."""
    p = lead or {}
    return {
        "company_name": company.get("name"),
        "company_slug": company.get("slug"),
        "batch": company.get("batch"),
        "status": company.get("status"),
        "team_size": company.get("team_size"),
        "company_website": company.get("website"),
        "company_domain": company.get("_domain"),
        "domain_source": company.get("_domain_source"),
        "company_linkedin": company.get("linkedin_url"),
        "employee_rank": rank,
        "source": source,
        # Fall back to the People-tab name/headline when the profile itself
        # gave us nothing - a blocked profile still yields a usable row.
        "name": p.get("name") or found.get("name"),
        "first_name": p.get("first_name"),
        "last_name": p.get("last_name"),
        "headline": p.get("headline") or found.get("headline"),
        "role_family": p.get("role_family") or classify(
            p.get("headline") or found.get("headline") or ""),
        "location": p.get("location"),
        "about": p.get("about"),
        "employee_linkedin": found.get("url"),
        "email": p.get("email"),
        "email_source": p.get("email_source"),
        "email_confidence": p.get("email_confidence"),
        "email_pattern": p.get("email_pattern"),
        "email_candidates_tried": p.get("email_candidates_tried"),
        "x_handle": p.get("x_handle"),
        "portfolio_urls": p.get("portfolio_urls"),
        "websites": p.get("websites"),
        "featured_docs": p.get("featured_docs"),
        "featured_images": p.get("featured_images"),
        "years_experience": p.get("years_experience"),
        "num_companies": p.get("num_companies"),
        "companies": p.get("companies"),
        "description": p.get("description"),
        "scrape_status": status,
        "scraped_at": p.get("_scraped_at", ""),
    }


def resolve_email(lead: dict, company: dict, args, gov, store,
                  claimed: dict | None = None) -> dict:
    """
    Fill in the email fields on a scraped lead, cheapest source first.

    Order matters: everything above the pattern stage is a published address
    that costs nothing to trust, while the pattern stage spends probe budget
    against an undocumented rate limit. Stop at the first hit.
    """
    lead.setdefault("email_confidence", "")
    lead.setdefault("email_pattern", "")
    lead.setdefault("email_candidates_tried", 0)

    first, last = lead.get("first_name") or "", lead.get("last_name") or ""
    domain = company.get("_domain") or ""

    # 1. LinkedIn contact panel / about text - already found by LeadScraper
    if lead.get("email"):
        lead["email_confidence"] = "verified"
        if domain and lead["email"].endswith("@" + domain) and first and last:
            learn(store, domain, lead["email"], first, last, source="contact_info")
            save_store(store)
        return lead

    # 2. the person's own site, then X - free, no rate limit of consequence
    if args.scan_portfolio:
        urls = [u.strip() for u in (lead.get("portfolio_urls") or "").split(",") if u.strip()]
        if urls:
            hit = portfolio_scan.scan(urls, first, last, delay=args.web_delay)
            if hit["email"]:
                lead.update(email=hit["email"], email_source="portfolio",
                            email_confidence="verified")
                return lead

        if lead.get("x_handle"):
            hit = portfolio_scan.scan_x(lead["x_handle"], delay=args.web_delay)
            if hit:
                lead.update(email=hit, email_source="x", email_confidence="verified")
                return lead

    # 3. construct from the domain's convention, verify if a backend is on
    if not (domain and first):
        lead["email_confidence"] = "none"
        return lead

    r = email_finder.find_email(
        first, last, domain, backend=args.verify,
        mail_from=args.mail_from, gov=gov, store=store)

    lead.update(
        email=r["email"], email_source=r["source"] or "generated",
        email_confidence=r["confidence"], email_pattern=r["pattern"],
        email_candidates_tried=r["tried"],
    )

    # Two colleagues cannot share a mailbox. When a generic candidate like
    # last@ or first@ happens to hit a real address, it tends to hit the SAME
    # real address for everyone who shares that name part - a stranger's inbox,
    # confirmed to exist and confidently wrong. Downgrade both sides.
    if claimed is not None and r["email"]:
        owner = claimed.get(r["email"])
        if owner and owner is not lead:
            # Early warning only. The authoritative fix is flag_collisions(),
            # which runs over the finished rows - this lead's row has not been
            # appended yet and the owner's already has been.
            lead["email_confidence"] = "ambiguous"
            lead["email_source"] = "collision"
            log(f"[employees] collision: {r['email']} matched both "
                f"{owner.get('name')!r} and {lead.get('name')!r}")
        else:
            claimed[r["email"]] = lead

    return lead


FREE_MAIL = {
    "gmail.com", "googlemail.com", "yahoo.com", "hotmail.com", "outlook.com",
    "icloud.com", "proton.me", "protonmail.com", "aol.com", "live.com",
    "me.com", "gmx.com", "mail.com", "yandex.ru", "qq.com", "163.com",
}


def _is_free_mail(email: str) -> bool:
    """A personal gmail is a real address but not a work address - it does not
    belong in a company outbound list, however it was obtained."""
    return (email or "").split("@")[-1].lower() in FREE_MAIL


def flag_collisions(rows: list[dict]) -> int:
    """
    Flag every address handed to more than one person at the same company.

    Done as a pass over the finished rows rather than inline, because rows are
    snapshots taken when each person is appended - flagging the second person
    cannot reach back and correct the first. Also catches duplicates that came
    from cache, which never went through the inline check at all.
    """
    seen: dict[tuple, list[dict]] = {}
    for r in rows:
        if r.get("email"):
            seen.setdefault((r.get("company_slug"), r["email"].lower()), []).append(r)

    flagged = 0
    for (_, addr), group in seen.items():
        if len(group) < 2:
            continue
        for r in group:
            r["email_confidence"] = "ambiguous"
            r["email_source"] = "collision"
            flagged += 1
        log(f"[employees] collision: {addr} shared by "
            f"{', '.join(repr(g.get('name')) for g in group)} -- do not mail")
    return flagged


def load_companies(path: str, batches: list[str], min_team: int,
                   limit: int | None, allow_search: bool) -> list[dict]:
    """Companies we can look up people for, largest team first."""
    if not os.path.exists(path):
        raise SystemExit(
            f"{path} not found -- run `python3 yc_scrape.py` first.")

    companies = json.load(open(path))
    wanted = {b.lower() for b in batches}

    out = []
    for c in companies:
        if wanted and (c.get("batch") or "").lower() not in wanted:
            continue
        if (c.get("team_size") or 0) < min_team:
            continue
        c = dict(c)
        c["_company_slug"] = company_slug_of(c.get("linkedin_url"))
        # Resolved lazily in run(): it costs DNS (and sometimes an HTTP HEAD)
        # per company, so only companies we actually process should pay for it.
        c["_domain"] = ""
        c["_domain_source"] = ""
        # Without a company page we can only fall back to a fuzzy name search.
        if not c["_company_slug"] and not allow_search:
            continue
        out.append(c)

    # Bigger teams expose more people, so they make better test targets.
    out.sort(key=lambda c: -(c.get("team_size") or 0))
    return out[:limit] if limit else out


async def run(args: argparse.Namespace) -> None:
    companies = load_companies(
        args.companies, args.batch, args.min_team, args.limit, args.fallback_search)
    if not companies:
        raise SystemExit("No companies matched.")

    rl = RunLog(args.log_file, total=len(companies))
    rl.start(f"{len(companies)} companies x up to {args.per_company} "
             f"{args.role_keywords or 'people'} | verify={args.verify} "
             f"| delay={args.delay}s")
    rl.note(f"output: {os.path.join(OUT_DIR, 'company_employees.xlsx')}")

    pacer = Pacer(base=args.pace_base, break_every=args.break_every,
                  break_for=args.break_for,
                  session_max_minutes=args.session_minutes,
                  max_actions=args.session_max_actions, log=rl.note)

    store = load_store()
    gov = email_finder.Governor(spacing=args.probe_spacing,
                                daily_cap=args.max_probes_per_day)

    # LeadScraper is 2-3 page loads per person, not PersonScraper's 13.
    est = len(companies) * (1 + (args.per_company * 3 if not args.no_profiles else 0))
    log(f"[employees] {len(companies)} companies x up to {args.per_company} people "
        f"(~{est} page loads, ~{args.delay:.0f}s apart) | verify={args.verify}")
    if args.verify == 'smtp':
        log(f"[employees] probe budget: {gov.daily_cap - gov.used} left today "
            f"({gov.used} already used), {gov.spacing:.0f}s apart")

    if not os.path.exists(args.session):
        raise SystemExit(
            f"No session file at {args.session}.\n"
            "Log in manually once to create it:\n"
            "  python3 create_linkedin_session.py")

    rows: list[dict] = []
    empty_streak = 0
    fetched = fails = streak = 0
    stopped: str | None = None
    browser = None

    try:
        browser = await BrowserManager(headless=not args.headed).__aenter__()
        await browser.load_session(args.session)
        finder = PeopleSearchScraper(browser.page)
        scraper = LeadScraper(browser.page)
        log(f"[employees] session loaded from {args.session}")

        for ci, company in enumerate(companies, 1):
            name = company.get("name") or "?"
            cslug = company["_company_slug"]

            # Where this company actually receives mail. Empty means don't
            # guess addresses for it -- a blank cell beats five confident
            # addresses on a domain that bounces.
            md = email_finder.resolve_mail_domain(
                company.get("website") or "", company.get("slug") or "")
            company["_domain"] = md["domain"]
            company["_domain_source"] = md["source"]
            if not md["domain"]:
                log(f"[employees] {name}: no mail domain found "
                    f"(website={company.get('website')}) -- emails will be blank")

            # --- find people at this company -------------------------------
            try:
                if cslug:
                    # Ask the People tab for the role rather than filtering
                    # afterwards: it returns ~12 people and does not paginate,
                    # so a client-side filter can legitimately return zero at a
                    # company with hundreds of engineers.
                    found = await finder.search_company_people(
                        cslug, limit=args.per_company, keywords=args.role_keywords)
                    source = "company_people" + ("_kw" if args.role_keywords else "")
                else:
                    found = []
                    source = ""

                if not found and args.fallback_search:
                    found = await finder.search_people(name, limit=args.per_company)
                    source = "keyword_search"
            except Exception as e:
                msg = str(e)
                if any(w in f"{msg} {browser.page.url}".lower() for w in FATAL):
                    stopped = msg
                    break
                log(f"[employees] {name}: people lookup failed: {msg[:140]}")
                continue

            if not found:
                log(f"[employees] {ci:>4}/{len(companies)} {name}: no people found")
                empty_streak += 1
                # Individual companies legitimately have no engineers; five in
                # a row means the session is dead, not that YC hired nobody.
                if empty_streak >= 5:
                    stopped = (f"{empty_streak} companies in a row returned no people - "
                               "the LinkedIn session is almost certainly revoked")
                    break
                continue
            empty_streak = 0

            # Filter on the People-tab headline, before any profile load: a
            # consumer company's first page of "people" is mostly support and
            # ops, and each one we skip here is a page load and a probe saved.
            if args.engineers_only:
                kept = [f for f in found if classify(f.get("headline") or "") == "engineer"]
                dropped = len(found) - len(kept)
                if dropped:
                    log(f"[employees] {name}: skipped {dropped} non-engineering "
                        f"({', '.join(sorted({classify(f.get('headline') or '') for f in found if f not in kept}))})")
                found = kept
                if not found:
                    log(f"[employees] {ci:>4}/{len(companies)} {name}: no engineers on the first page")
                    continue

            log(f"[employees] {ci:>4}/{len(companies)} {name}: {len(found)} people ({source})")

            # addresses handed out at THIS company, to catch two colleagues
            # resolving to one mailbox
            claimed: dict = {}

            # --- scrape each person ----------------------------------------
            for rank, person_ref in enumerate(found, 1):
                pslug = slug_of(person_ref["url"])
                if not pslug:
                    continue

                if args.no_profiles:
                    # Still worth an address: the People tab gave us a name,
                    # and the pattern stage needs nothing more than that.
                    lead = {
                        "name": person_ref.get("name"),
                        "headline": person_ref.get("headline"),
                    }
                    lead["first_name"], lead["last_name"] = split_name(lead["name"] or "")
                    lead = resolve_email(lead, company, args, gov, store, claimed)
                    r = row_of(company, person_ref, rank, lead, "not_scraped", source)
                    rows.append(r)
                    rl.row(name, rank, r["name"] or "?", r["email"],
                           r["email_confidence"], r["role_family"])
                    continue

                person = None if args.refresh else cache_get(pslug)
                if person is not None:
                    r = row_of(company, person_ref, rank, person,
                               person.get("_status", "cached"), source)
                    rows.append(r)
                    rl.row(name, rank, r["name"] or "?", r["email"],
                           r["email_confidence"], r["role_family"], cached=True)
                    continue

                if fetched:
                    await pacer.wait("profile")
                fetched += 1

                try:
                    person = await scraper.scrape(
                        profile_url(pslug), scan_posts=args.scan_posts,
                        read_experience=not args.no_experience)

                    # A revoked session still returns HTTP 200 - LinkedIn just
                    # serves the logged-out page. Without this check those get
                    # cached as real people ("Sign Up" / "Join LinkedIn"), which
                    # poisons the cache permanently and the run keeps going,
                    # burning every remaining company for nothing.
                    if (person.get("name") or "").strip() in LOGGED_OUT_NAMES or \
                       (person.get("headline") or "").strip() in LOGGED_OUT_HEADLINES:
                        stopped = ("LinkedIn session is no longer valid - the "
                                   "logged-out page is being served. Re-create "
                                   "linkedin_session.json before resuming.")
                        break
                    person = resolve_email(person, company, args, gov, store, claimed)
                    person["_scraped_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                    person["_status"] = "ok"
                    cache_put(pslug, person)
                    r = row_of(company, person_ref, rank, person, "ok", source)
                    rows.append(r)
                    rl.row(name, rank, r["name"] or "?", r["email"],
                           r["email_confidence"], r["role_family"])
                    streak = 0
                except Exception as e:
                    fails += 1
                    streak += 1
                    msg = str(e)
                    if any(w in f"{msg} {browser.page.url}".lower() for w in FATAL):
                        stopped = msg
                        rows.append(row_of(company, person_ref, rank, None,
                                           f"blocked: {msg[:120]}", source))
                        break

                    log(f"[employees] {pslug}: {msg[:160]}")
                    rows.append(row_of(company, person_ref, rank, None,
                                       f"failed: {msg[:120]}", source))
                    if streak >= args.max_failures:
                        stopped = f"{streak} consecutive failures"
                        break


            if ci % max(args.flush_every, 1) == 0:
                write_outputs("company_employees", rows, COLS, quiet=True)
                vnow = [r for r in rows
                        if r.get("email_confidence") == "verified" and r.get("email")
                        and not _is_free_mail(r["email"])]
                write_outputs("company_employees_verified", vnow, COLS, quiet=True)
                rl.checkpoint(f"{len(rows)} rows / {len(vnow)} verified")

            done_rows = [r for r in rows if r.get("company_slug") == company.get("slug")]
            rl.company(
                ci, name,
                found=len(found),
                scraped=sum(1 for r in done_rows if r.get("scrape_status") in ("ok", "cached")),
                rows=len(done_rows),
                emails=dict(Counter(r.get("email_confidence") or "none" for r in done_rows)),
            )

            if stopped:
                break

            # Pause between companies too - back-to-back People tabs are the
            # most bot-shaped part of this run.
            await pacer.wait("company")

            # A finite session is the strongest single signal: nobody browses
            # profiles for ten hours without stopping. Ending cleanly and
            # resuming later beats being cut off mid-run.
            reason = pacer.exhausted()
            if reason:
                stopped = reason
                break

    except KeyboardInterrupt:
        stopped = "interrupted"
    finally:
        if browser is not None:
            await browser.__aexit__(None, None, None)

    flag_collisions(rows)
    write_outputs("company_employees", rows, COLS)
    rl.note(f"pacing: {pacer.summary()}")
    rl.finish(len(rows), stopped)

    # A second sheet holding only addresses a mail server actually confirmed.
    # Written separately rather than as a filter you have to remember to apply:
    # the full sheet mixes verified rows with guesses and known-wrong shared
    # mailboxes, and mailing those bounces onto your sending reputation.
    verified = [r for r in rows
                if r.get("email_confidence") == "verified" and r.get("email")
                and not _is_free_mail(r["email"])]
    write_outputs("company_employees_verified", verified, COLS)

    ok = sum(1 for r in rows if r["scrape_status"] in ("ok", "cached"))
    tiers = Counter(r.get("email_confidence") or "none" for r in rows)
    log(f"[employees] {len(rows)} rows | {ok} profiles | "
        f"{len({r['company_name'] for r in rows})} companies")
    log(f"[employees] emails: "
        f"{tiers['verified']} verified | {tiers['pattern']} pattern | "
        f"{tiers['guess']} guess | {tiers['none']} none")
    by_source = Counter(r.get("email_source") for r in rows if r.get("email_source"))
    if by_source:
        log(f"[employees] sources: {dict(by_source)}")
    if args.verify == "smtp":
        log(f"[employees] probes used today: {gov.used}/{gov.daily_cap}")
        if gov.halted:
            log(f"[employees] verifier halted: {gov.halted}")
    if stopped:
        log(f"[employees] STOPPED EARLY: {stopped}")
        log("[employees] Progress is cached -- rerun to resume, but if LinkedIn "
            "flagged the session, wait it out first.")
        sys.exit(1)


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Scrape N LinkedIn employees per YC company.")
    ap.add_argument("--companies", default=os.path.join(OUT_DIR, "company_details.json"))
    ap.add_argument("--session", default=SESSION,
                    help="LinkedIn session file (see create_linkedin_session.py)")
    ap.add_argument("--per-company", type=int, default=5,
                    help="employees to take per company (default 5)")
    ap.add_argument("--batch", action="append", default=[],
                    help="restrict to a YC batch, repeatable")
    ap.add_argument("--min-team", type=int, default=0,
                    help="skip companies smaller than this")
    ap.add_argument("--limit", type=int, help="only process first N companies")
    ap.add_argument("--no-profiles", action="store_true",
                    help="collect names/headlines/URLs only, skip full profile scrape")
    ap.add_argument("--delay", type=float, default=8.0,
                    help="seconds between page fetches, jittered (default 8)")
    ap.add_argument("--fallback-search", action="store_true",
                    help="use fuzzy keyword search when a company has no LinkedIn page")
    ap.add_argument("--max-failures", type=int, default=5,
                    help="abort after this many consecutive profile failures")
    ap.add_argument("--flush-every", type=int, default=10)
    ap.add_argument("--headed", action="store_true", help="show the browser")
    ap.add_argument("--refresh", action="store_true", help="ignore cached profiles")

    g = ap.add_argument_group("email finding")
    g.add_argument("--verify", choices=["none", "smtp", "api"], default="none",
                   help="how to confirm generated addresses (default none: "
                        "generate only, never probe)")
    g.add_argument("--mail-from", default="",
                   help="sender address for SMTP probes; required for --verify smtp")
    g.add_argument("--scan-portfolio", action="store_true",
                   help="fetch linked personal sites / X looking for a published address")
    g.add_argument("--pace-base", type=float, default=12.0,
                   help="median seconds between page loads (log-normal, long-tailed)")
    g.add_argument("--break-every", type=int, default=25,
                   help="take a longer break after this many page loads (0=never)")
    g.add_argument("--break-for", type=float, default=180.0,
                   help="median length of that break, seconds")
    g.add_argument("--session-minutes", type=float, default=0,
                   help="stop cleanly after this many minutes (0=no limit)")
    g.add_argument("--session-max-actions", type=int, default=0,
                   help="stop cleanly after this many page loads (0=no limit)")
    g.add_argument("--log-file", default=os.path.join(OUT_DIR, "run_employees.log"),
                   help="progress log, one line per company; tail -f it to watch")
    g.add_argument("--role-keywords", default="",
                   help="server-side People-tab role filter, e.g. \"software engineer\". "
                        "Set automatically by --engineers-only.")
    g.add_argument("--engineers-only", action="store_true",
                   help="keep only software-engineering headlines (drops support, "
                        "sales, ops, and non-software engineering)")
    g.add_argument("--no-experience", action="store_true",
                   help="skip the /details/experience page: saves one navigation "
                        "per person (~30%% faster) at the cost of years_experience, "
                        "num_companies and companies")
    g.add_argument("--scan-posts", action="store_true",
                   help="also read each person's recent activity (one extra page load)")
    g.add_argument("--max-probes-per-day", type=int, default=150,
                   help="hard ceiling on SMTP probes per day (default 150)")
    g.add_argument("--probe-spacing", type=float, default=5.0,
                   help="seconds between SMTP probes, widened on deferrals")
    g.add_argument("--web-delay", type=float, default=1.0,
                   help="seconds between portfolio page fetches")

    args = ap.parse_args()

    # --engineers-only implies the server-side query; the headline classifier
    # then runs as a second pass over what comes back.
    if args.engineers_only and not args.role_keywords:
        args.role_keywords = "software engineer"

    if args.verify == "smtp" and not args.mail_from:
        raise SystemExit(
            "--mail-from is required for --verify smtp.\n"
            "Mail servers penalise probes whose sender domain does not resolve, "
            "so use a real address you control.")

    asyncio.run(run(args))


if __name__ == "__main__":
    main()
