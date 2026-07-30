#!/usr/bin/env python3
"""
Apollo.io enrichment for scraped YC companies.

Reads out/companies.json (produced by yc_scrape.py) and, for each company,
pulls people via Apollo's official API:

  Stage 1  people search   -> name, title, LinkedIn URL, employment history,
                              seniority, location.  Cheap, no email credits.
  Stage 2  reveal (opt-in) -> verified work email via the enrichment endpoint.
                              CONSUMES APOLLO CREDITS.  Off unless --reveal.

Leadership titles are requested first so CEO/CTO/founder always land in the
per-company quota, then the remaining slots fill with the other titles.

Requires an Apollo API key:
    export APOLLO_API_KEY=...

Usage:
    python3 enrich_apollo.py --limit 5                  # dry sanity run
    python3 enrich_apollo.py --per-company 10
    python3 enrich_apollo.py --per-company 10 --reveal  # spends credits
    python3 enrich_apollo.py --titles "ceo,cto,head of engineering"

Free-tier limits are the defaults (50 req/min, 600 req/day). The daily counter
persists to .apollo_usage.json so restarts don't blow through the cap. Raise
with --rpm/--rpd on a paid plan.

Nothing here scrapes LinkedIn. Apollo returns the LinkedIn URL as a licensed
data field. You remain the sender of record for anything you mail -- CAN-SPAM
and GDPR obligations sit with you, not with Apollo.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import threading
import time

from yc_scrape import HERE, OUT_DIR, http, log, write_outputs

API = "https://api.apollo.io/api/v1"
CACHE = os.path.join(HERE, "cache_apollo")
USAGE_FILE = os.path.join(HERE, ".apollo_usage.json")

LEADERSHIP = [
    "ceo", "chief executive officer", "founder", "co-founder",
    "cto", "chief technology officer",
]
DEFAULT_OTHER = [
    "vp engineering", "head of engineering", "engineering manager",
    "director of engineering", "software engineer", "head of product",
]


# --------------------------------------------------------------------------
# Rate limiting -- free tier is 50/min, 200/hour, 600/day
# --------------------------------------------------------------------------

class Limiter:
    def __init__(self, rpm: int, rpd: int):
        self.rpm, self.rpd = rpm, rpd
        self.lock = threading.Lock()
        self.minute_marks: list[float] = []
        self.day, self.day_count = self._load()

    def _today(self) -> str:
        return datetime.date.today().isoformat()

    def _load(self) -> tuple[str, int]:
        if os.path.exists(USAGE_FILE):
            try:
                d = json.load(open(USAGE_FILE))
                if d.get("day") == self._today():
                    return d["day"], int(d.get("count", 0))
            except Exception:
                pass
        return self._today(), 0

    def _save(self) -> None:
        tmp = USAGE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"day": self.day, "count": self.day_count}, f)
        os.replace(tmp, USAGE_FILE)

    def take(self) -> None:
        while True:
            with self.lock:
                now = time.time()
                if self._today() != self.day:
                    self.day, self.day_count = self._today(), 0

                if self.day_count >= self.rpd:
                    raise SystemExit(
                        f"Daily Apollo cap reached ({self.rpd} requests today).\n"
                        f"Progress is cached -- rerun tomorrow to resume, or "
                        f"raise --rpd on a paid plan."
                    )

                self.minute_marks = [t for t in self.minute_marks if now - t < 60]
                if len(self.minute_marks) < self.rpm:
                    self.minute_marks.append(now)
                    self.day_count += 1
                    self._save()
                    return
                wait = 60 - (now - self.minute_marks[0]) + 0.05
            time.sleep(max(wait, 0.1))

    def remaining_today(self) -> int:
        return max(0, self.rpd - self.day_count)


# --------------------------------------------------------------------------

def apollo(path: str, payload: dict, key: str, limiter: Limiter) -> dict:
    limiter.take()
    raw = http(
        f"{API}/{path}",
        data=json.dumps(payload).encode(),
        headers={
            "Content-Type": "application/json",
            "Cache-Control": "no-cache",
            "accept": "application/json",
            "x-api-key": key,
        },
    )
    return json.loads(raw)


def cached(name: str, fn):
    os.makedirs(CACHE, exist_ok=True)
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in name)[:180]
    path = os.path.join(CACHE, f"{safe}.json")
    if os.path.exists(path):
        try:
            return json.load(open(path))
        except json.JSONDecodeError:
            pass
    val = fn()
    with open(path, "w") as f:
        json.dump(val, f)
    return val


def domain_of(company: dict) -> str | None:
    url = (company.get("website") or "").strip()
    if not url:
        return None
    d = url.split("//")[-1].split("/")[0].split("?")[0].lower()
    if d.startswith("www."):
        d = d[4:]
    return d or None


# --------------------------------------------------------------------------

def search_people(domain: str, titles: list[str], n: int,
                  key: str, limiter: Limiter) -> list[dict]:
    def go():
        return apollo("mixed_people/search", {
            "q_organization_domains_list": [domain],
            "person_titles": titles,
            "page": 1,
            "per_page": n,
        }, key, limiter)

    tag = ",".join(titles)[:40]
    res = cached(f"search_{domain}_{tag}_{n}", go)
    return res.get("people") or res.get("contacts") or []


def reveal(person: dict, key: str, limiter: Limiter) -> dict:
    """Enrichment endpoint -- unlocks the email. Costs a credit."""
    pid = person.get("id")

    def go():
        return apollo("people/match", {
            "id": pid,
            "first_name": person.get("first_name"),
            "last_name": person.get("last_name"),
            "domain": (person.get("organization") or {}).get("primary_domain"),
            "reveal_personal_emails": False,
        }, key, limiter)

    res = cached(f"match_{pid}", go)
    return res.get("person") or {}


def flatten(company: dict, p: dict) -> dict:
    org = p.get("organization") or {}
    hist = p.get("employment_history") or []
    past = "; ".join(
        f"{h.get('organization_name')} ({h.get('title')})"
        for h in hist[:6] if h.get("organization_name")
    )
    email = p.get("email") or ""
    if "email_not_unlocked" in email:
        email = ""  # masked placeholder -- treat as absent
    return {
        "company_name": company.get("name"),
        "company_slug": company.get("slug"),
        "batch": company.get("batch"),
        "company_domain": domain_of(company),
        "company_industry": company.get("industry"),
        "company_tags": ", ".join(company.get("tags") or []),
        "company_team_size": company.get("team_size"),
        "person_name": p.get("name"),
        "title": p.get("title"),
        "seniority": p.get("seniority"),
        "departments": ", ".join(p.get("departments") or []),
        "linkedin_url": p.get("linkedin_url"),
        "twitter_url": p.get("twitter_url"),
        "github_url": p.get("github_url"),
        "email": email,
        "email_status": p.get("email_status"),
        "location": ", ".join(
            x for x in [p.get("city"), p.get("state"), p.get("country")] if x
        ),
        "current_org": org.get("name"),
        "past_experience": past,
        "apollo_id": p.get("id"),
    }


def is_leader(p: dict) -> bool:
    t = (p.get("title") or "").lower()
    return any(k in t for k in ("ceo", "chief exec", "founder", "cto", "chief tech"))


COLS = [
    "company_name", "batch", "company_domain", "person_name", "title",
    "seniority", "email", "email_status", "linkedin_url", "past_experience",
    "current_org", "location", "departments", "twitter_url", "github_url",
    "company_industry", "company_tags", "company_team_size", "company_slug",
    "apollo_id",
]


def main() -> None:
    ap = argparse.ArgumentParser(description="Enrich YC companies via Apollo.io")
    ap.add_argument("--companies", default=os.path.join(OUT_DIR, "companies.json"))
    ap.add_argument("--per-company", type=int, default=10)
    ap.add_argument("--titles", default=",".join(DEFAULT_OTHER),
                    help="comma-separated non-leadership titles to fill remaining slots")
    ap.add_argument("--reveal", action="store_true",
                    help="unlock verified emails via the enrichment endpoint (SPENDS CREDITS)")
    ap.add_argument("--rpm", type=int, default=50, help="requests/minute (free: 50)")
    ap.add_argument("--rpd", type=int, default=600, help="requests/day (free: 600)")
    ap.add_argument("--limit", type=int, help="only process the first N companies")
    args = ap.parse_args()

    key = os.environ.get("APOLLO_API_KEY")
    if not key:
        raise SystemExit("Set APOLLO_API_KEY first:  export APOLLO_API_KEY=...")

    if not os.path.exists(args.companies):
        raise SystemExit(f"{args.companies} not found -- run yc_scrape.py first.")

    companies = json.load(open(args.companies))
    if args.limit:
        companies = companies[:args.limit]

    limiter = Limiter(args.rpm, args.rpd)
    other = [t.strip() for t in args.titles.split(",") if t.strip()]

    log(f"[apollo] {len(companies)} companies, {args.per_company}/company, "
        f"reveal={args.reveal}, budget today={limiter.remaining_today()}")

    rows: list[dict] = []
    for i, c in enumerate(companies, 1):
        dom = domain_of(c)
        if not dom:
            continue

        try:
            leaders = search_people(dom, LEADERSHIP, min(5, args.per_company), key, limiter)
            slots = args.per_company - len(leaders)
            rest = search_people(dom, other, slots, key, limiter) if slots > 0 else []
        except SystemExit:
            raise
        except Exception as e:
            log(f"[apollo] {dom}: {e}")
            continue

        seen, people = set(), []
        for p in leaders + rest:
            if p.get("id") in seen:
                continue
            seen.add(p.get("id"))
            people.append(p)
        people = people[:args.per_company]

        if args.reveal:
            for idx, p in enumerate(people):
                try:
                    people[idx] = {**p, **reveal(p, key, limiter)}
                except SystemExit:
                    raise
                except Exception as e:
                    log(f"[apollo] reveal {p.get('name')}: {e}")

        rows.extend(flatten(c, p) for p in people)
        nlead = sum(1 for p in people if is_leader(p))
        log(f"[apollo] {i}/{len(companies)} {c.get('name')[:24]:<24} "
            f"{len(people):>2} people ({nlead} leadership)  total={len(rows)}")

    write_outputs("people", rows, COLS)

    with_email = sum(1 for r in rows if r["email"])
    with_li = sum(1 for r in rows if r["linkedin_url"])
    log(f"[apollo] {len(rows)} people | {with_li} LinkedIn | {with_email} emails")
    if not args.reveal and rows:
        log("[apollo] emails blank by design -- rerun with --reveal to unlock (costs credits)")


if __name__ == "__main__":
    main()
