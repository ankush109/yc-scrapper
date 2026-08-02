#!/usr/bin/env python3
"""
Build a diversified outbound list, without hammering LinkedIn.

Discovery runs through a search engine, not the LinkedIn People tab. The SERP
title already carries what the People tab gave us -

    "Brian Le - Software Engineer @ Stripe | LinkedIn"  ->  linkedin.com/in/brianql

- so 100 companies costs ~100 search queries instead of ~1,100 LinkedIn page
loads, and LinkedIn is never contacted for discovery at all.

Three things this enforces that a naive scrape does not:

  diversity   a hard per-company cap, and companies are visited round-robin.
              500 addresses from 5 companies is not a campaign list.
  dedup       a ledger of every slug and address already produced. Rerunning
              never re-scrapes or re-emits someone, so the list grows across
              days instead of repeating.
  honesty     email_confidence travels with every row. Sending to `guess`
              addresses bounces, and bounce rate is what burns a sending
              domain - so verified rows are written to their own file.

    python3 build_campaign_list.py --target 500 --per-company 5 --backend ddg
    python3 build_campaign_list.py --target 500 --verify smtp --mail-from you@you.com
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import time

import email_finder
from email_patterns import load_store, save_store
from role_filter import classify
from run_log import RunLog
from search_people import search_people
from yc_scrape import OUT_DIR, log, write_outputs

LEDGER = os.path.join(OUT_DIR, "campaign_ledger.json")

COLS = [
    "company_name", "company_domain", "batch", "team_size",
    "name", "first_name", "last_name", "headline", "role_family",
    "linkedin_url",
    "email", "email_confidence", "email_source", "email_pattern",
    "discovered_via", "added_at",
]


# --------------------------------------------------------------------------- #
# ledger

def load_ledger() -> dict:
    """
    Everyone already produced, so a rerun extends the list instead of repeating.

    Keyed two ways because both matter: `slugs` stops us re-discovering a
    person, `emails` stops the same address arriving twice under different
    spellings of a name.
    """
    if os.path.exists(LEDGER):
        try:
            d = json.load(open(LEDGER))
            return {"slugs": set(d.get("slugs", [])),
                    "emails": set(d.get("emails", [])),
                    "per_company": d.get("per_company", {})}
        except (json.JSONDecodeError, OSError):
            pass
    return {"slugs": set(), "emails": set(), "per_company": {}}


def save_ledger(led: dict) -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    tmp = LEDGER + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"slugs": sorted(led["slugs"]),
                   "emails": sorted(led["emails"]),
                   "per_company": led["per_company"]}, f, indent=1)
    os.replace(tmp, LEDGER)


# --------------------------------------------------------------------------- #

def load_companies(min_team: int, batches: list[str]) -> list[dict]:
    """Companies with a trustworthy mail domain - no domain, no address."""
    path = os.path.join(OUT_DIR, "company_domains.json")
    if not os.path.exists(path):
        raise SystemExit(f"{path} not found - run build_domain_directory.py first.")

    wanted = {b.lower() for b in batches}
    out = []
    for c in json.load(open(path)):
        if not c.get("mail_domain") or c.get("confidence") not in ("high", "medium"):
            continue
        if c.get("status") != "Active":
            continue
        if (c.get("team_size") or 0) < min_team:
            continue
        if wanted and (c.get("batch") or "").lower() not in wanted:
            continue
        out.append(c)
    return out


def split_name(full: str) -> tuple[str, str]:
    parts = [p for p in (full or "").replace(".", " ").split() if len(p) > 1]
    return (parts[0], parts[-1]) if len(parts) >= 2 else ("", "")


def discover_from_yc(companies: list[dict], per_company: int,
                     led: dict, rl: RunLog) -> list[tuple[dict, dict]]:
    """
    People straight out of the YC dataset - no search engine, no LinkedIn.

    yc_scrape.py already recorded founder names against every company, and
    the domain directory already resolved where each company receives mail.
    Name + domain is everything the email generator needs, so this source is
    fully offline: nothing to rate limit, nothing to get blocked.

    Founders rather than engineers, which for outbound is usually the better
    target anyway - and it is naturally diversified, since a company only has
    one or two.
    """
    by_slug = {}
    for c in json.load(open(os.path.join(OUT_DIR, "company_details.json"))):
        by_slug.setdefault(c.get("slug"), c)

    found: list[tuple[dict, dict]] = []
    for c in companies:
        detail = by_slug.get(c.get("slug"))
        if not detail:
            continue
        already = led["per_company"].get(c["name"], 0)
        if already >= per_company:
            continue

        names = [n.strip() for n in (detail.get("founder_names") or "").split("|") if n.strip()]
        links = [l.strip() for l in (detail.get("founder_linkedins") or "").split("|")]
        titles = (detail.get("ceo_title") or "").strip()

        kept = 0
        for i, name in enumerate(names):
            if kept >= per_company - already:
                break
            if len(name.split()) < 2:          # need first+last to build an address
                continue
            url = links[i] if i < len(links) else ""
            slug = url.rstrip("/").split("/in/")[-1].lower() if "/in/" in url else f"yc:{c['slug']}:{i}"
            if slug in led["slugs"]:
                continue
            led["slugs"].add(slug)
            found.append((c, {
                "name": name,
                "headline": titles if (i == 0 and titles) else "Founder",
                "url": url, "slug": slug, "source": "yc_dataset",
            }))
            kept += 1
        if kept:
            rl.note(f"{c['name'][:24]:26} yc dataset -> {kept} founders")
    return found


async def discover(companies: list[dict], role: str, per_company: int,
                   backend: str, concurrency: int, delay: float,
                   led: dict, rl: RunLog) -> list[tuple[dict, dict]]:
    """
    Search for people at many companies concurrently.

    Search is a different service from LinkedIn and from the mail servers, so
    this runs in parallel with nothing to trip: no shared rate limit, no
    account. It is also where the run spends most of its wall clock, which is
    why it is the part worth overlapping.
    """
    sem = asyncio.Semaphore(concurrency)
    found: list[tuple[dict, dict]] = []

    async def one(c: dict) -> None:
        already = led["per_company"].get(c["name"], 0)
        if already >= per_company:
            return
        async with sem:
            try:
                people = await asyncio.to_thread(
                    search_people, c["name"], role,
                    per_company * 2, backend, delay)
            except SystemExit:
                raise
            except Exception as e:
                rl.error(c["name"], f"search failed: {e}")
                return

        kept = 0
        for p in people:
            if kept >= per_company - already:
                break
            if p["slug"] in led["slugs"]:
                continue
            # The SERP is fuzzy - confirm the headline really is the role.
            if role and classify(p["headline"]) != "engineer":
                continue
            led["slugs"].add(p["slug"])
            found.append((c, p))
            kept += 1
        rl.note(f"{c['name'][:24]:26} search -> {len(people):>2} hits, {kept} kept")

    await asyncio.gather(*(one(c) for c in companies))
    return found


def make_email(company: dict, person: dict, args, gov, store) -> dict:
    first, last = split_name(person["name"])
    domain = company["mail_domain"]
    if not (first and domain):
        return {"email": "", "email_confidence": "none", "email_source": "",
                "email_pattern": ""}
    r = email_finder.find_email(first, last, domain, backend=args.verify,
                                mail_from=args.mail_from, gov=gov, store=store)
    return {"email": r["email"], "email_confidence": r["confidence"],
            "email_source": r["source"], "email_pattern": r["pattern"]}


async def run(args) -> None:
    led = load_ledger()
    companies = load_companies(args.min_team, args.batch)
    random.shuffle(companies)          # diversity: don't always start at the top

    rl = RunLog(args.log_file, total=args.target)
    rl.start(f"campaign list: target {args.target} addresses, "
             f"max {args.per_company}/company, backend={args.backend}, "
             f"verify={args.verify}")
    rl.note(f"{len(companies)} eligible companies | ledger has "
            f"{len(led['slugs'])} people, {len(led['emails'])} addresses already")

    store = load_store()
    gov = email_finder.Governor(spacing=args.probe_spacing,
                                daily_cap=args.max_probes_per_day)

    rows: list[dict] = []
    # Enough companies to reach the target even if some yield nothing.
    need = max(args.target // max(args.per_company, 1) * 3, 30)
    batch = companies[:need]

    if args.backend == "yc":
        rl.note(f"reading {len(batch)} companies from the YC dataset (offline)")
        pairs = discover_from_yc(batch, args.per_company, led, rl)
    else:
        rl.note(f"searching {len(batch)} companies, {args.concurrency} at a time")
        pairs = await discover(batch, args.role, args.per_company, args.backend,
                               args.concurrency, args.search_delay, led, rl)
    rl.note(f"discovery done: {len(pairs)} new people across "
            f"{len({c['name'] for c, _ in pairs})} companies")

    for company, person in pairs:
        if len(rows) >= args.target:
            break
        em = make_email(company, person, args, gov, store)
        if em["email"] and em["email"].lower() in led["emails"]:
            continue                      # same address via a different name
        if em["email"]:
            led["emails"].add(em["email"].lower())

        first, last = split_name(person["name"])
        rows.append({
            "company_name": company["name"], "company_domain": company["mail_domain"],
            "batch": company.get("batch"), "team_size": company.get("team_size"),
            "name": person["name"], "first_name": first, "last_name": last,
            "headline": person["headline"], "role_family": classify(person["headline"]),
            "linkedin_url": person["url"],
            **em,
            "discovered_via": person["source"],
            "added_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        })
        led["per_company"][company["name"]] = led["per_company"].get(company["name"], 0) + 1

        if len(rows) % 25 == 0:
            write_outputs(args.out, rows, COLS, quiet=True)
            save_ledger(led)
            rl.checkpoint(os.path.join(OUT_DIR, f"{args.out}.xlsx"))

    save_store(store)
    save_ledger(led)
    write_outputs(args.out, rows, COLS)
    verified = [r for r in rows if r["email_confidence"] == "verified"]
    write_outputs(args.out + "_verified", verified, COLS)

    from collections import Counter
    tiers = Counter(r["email_confidence"] for r in rows)
    per_co = Counter(r["company_name"] for r in rows)
    rl.note(f"tiers: {dict(tiers)}")
    rl.note(f"companies: {len(per_co)} | max per company: "
            f"{max(per_co.values()) if per_co else 0}")
    if args.verify == "smtp":
        rl.note(f"probes used: {gov.used}/{gov.daily_cap}"
                + (f" | halted: {gov.halted}" if gov.halted else ""))
    rl.finish(len(rows))

    log(f"[campaign] {len(rows)} rows -> {args.out}.xlsx "
        f"({len(verified)} verified) across {len(per_co)} companies")


def main() -> None:
    ap = argparse.ArgumentParser(description="Build a diversified outbound list.")
    ap.add_argument("--target", type=int, default=500)
    ap.add_argument("--per-company", type=int, default=5,
                    help="hard cap per company, for diversity")
    ap.add_argument("--role", default="software engineer")
    ap.add_argument("--backend", choices=["yc", "google_cse", "ddg"], default="yc",
                    help="yc = founders already in the YC dataset, fully offline "
                         "(default); google_cse = search API; ddg = keyless "
                         "search but throttles almost immediately")
    ap.add_argument("--concurrency", type=int, default=1,
                    help="parallel search queries (search has no LinkedIn limit)")
    ap.add_argument("--search-delay", type=float, default=12.0,
                    help="gap between queries; keyless DDG needs a real one")
    ap.add_argument("--min-team", type=int, default=20)
    ap.add_argument("--batch", action="append", default=[])
    ap.add_argument("--verify", choices=["none", "smtp", "api"], default="none")
    ap.add_argument("--mail-from", default="")
    ap.add_argument("--max-probes-per-day", type=int, default=150)
    ap.add_argument("--probe-spacing", type=float, default=6.0)
    ap.add_argument("--out", default="campaign_list")
    ap.add_argument("--log-file", default=os.path.join(OUT_DIR, "run_campaign.log"))
    args = ap.parse_args()

    if args.verify == "smtp" and not args.mail_from:
        raise SystemExit("--mail-from is required for --verify smtp")

    asyncio.run(run(args))


if __name__ == "__main__":
    main()
