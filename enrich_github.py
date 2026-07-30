#!/usr/bin/env python3
"""
Free people enrichment from GitHub for YC companies that have a GitHub org.

Reads out/company_details.json (from extract_details.py), takes each company's
github_url, lists the org's PUBLIC members, and pulls each member's profile:
name, role hints from bio, location, employer, blog, follower counts, and the
public email field where the person chose to publish one.

Only the profile `email` field is read -- the address the user deliberately put
on their public profile. Commit metadata is deliberately not mined: those
addresses are exposed as a side effect of git, not published as contact info.

Note GitHub's Acceptable Use Policy permits collecting public info via the API
but forbids using it "for spamming purposes, including sending unsolicited
emails to users or selling personal information, such as to recruiters." Use
this for research/enrichment; honour any do-not-contact request you receive.

Auth (strongly recommended -- 60 req/hr becomes 5,000 req/hr):
    export GITHUB_TOKEN=ghp_...      # no scopes needed for public data

Usage:
    python3 enrich_github.py --limit 20
    python3 enrich_github.py --max-members 10 --workers 4

Writes out/github_people.{xlsx,csv,json}, checkpointed every --flush-every orgs.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

from yc_scrape import HERE, OUT_DIR, log, write_outputs

API = "https://api.github.com"
GH_CACHE = os.path.join(HERE, "cache_github")

_lock = threading.Lock()
_state = {"remaining": None, "reset": 0}


def gh(path: str, token: str | None) -> object | None:
    """GET the GitHub API, honouring rate-limit headers. None on 404."""
    url = path if path.startswith("http") else f"{API}{path}"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "yc-scraper",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    for attempt in range(4):
        # If a previous call reported an exhausted budget, wait for the reset.
        with _lock:
            rem, reset = _state["remaining"], _state["reset"]
        if rem is not None and rem <= 1 and reset:
            wait = max(0, reset - time.time()) + 2
            if wait > 1:
                log(f"[github] rate limit hit -- sleeping {int(wait)}s")
                time.sleep(wait)
                with _lock:
                    _state["remaining"] = None

        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                with _lock:
                    r = resp.headers.get("X-RateLimit-Remaining")
                    if r is not None:
                        _state["remaining"] = int(r)
                        _state["reset"] = int(resp.headers.get("X-RateLimit-Reset", 0))
                return json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code in (403, 429):
                reset = int(e.headers.get("X-RateLimit-Reset", 0) or 0)
                with _lock:
                    _state["remaining"], _state["reset"] = 0, reset
                wait = max(0, reset - time.time()) + 2 if reset else 60
                log(f"[github] 403/429 -- sleeping {int(wait)}s")
                time.sleep(min(wait, 3600))
                continue
            if e.code >= 500 and attempt < 3:
                time.sleep(2 ** attempt)
                continue
            raise
        except Exception:
            if attempt < 3:
                time.sleep(2 ** attempt)
                continue
            raise
    return None


def cached(key: str, fn):
    os.makedirs(GH_CACHE, exist_ok=True)
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in key)[:180]
    path = os.path.join(GH_CACHE, f"{safe}.json")
    if os.path.exists(path):
        try:
            return json.load(open(path))
        except json.JSONDecodeError:
            pass
    val = fn()
    with open(path, "w") as f:
        json.dump(val, f)
    return val


ORG_RE = re.compile(r"github\.com/([A-Za-z0-9\-_.]+)", re.I)


def org_of(url: str) -> str | None:
    m = ORG_RE.search(url or "")
    if not m:
        return None
    name = m.group(1).strip("/")
    if name.lower() in ("orgs", "about", "features", "enterprise", "login"):
        return None
    return name


def members_of(org: str, token: str | None, cap: int) -> list[dict]:
    """Public org members; falls back to treating the handle as a user."""
    def go():
        out, page = [], 1
        while len(out) < cap and page <= 3:
            batch = gh(f"/orgs/{org}/public_members?per_page=100&page={page}",
                       token)
            if not batch:
                break
            out.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        if not out:
            # github_url sometimes points at a personal account, not an org.
            u = gh(f"/users/{org}", token)
            if u and u.get("type") == "User":
                return [{"login": u["login"]}]
            return []
        return out
    return (cached(f"members_{org}", go) or [])[:cap]


def profile(login: str, token: str | None) -> dict:
    return cached(f"user_{login}", lambda: gh(f"/users/{login}", token)) or {}


COLS = [
    "company_name", "batch", "github_org", "login", "person_name", "email",
    "company_field", "title_hint", "location", "blog", "twitter_username",
    "followers", "public_repos", "hireable", "profile_url", "joined",
    "company_website", "ceo_name", "ceo_linkedin",
]

TITLE_RE = re.compile(
    r"\b(ceo|cto|coo|founder|co-?founder|engineer|developer|swe|scientist|"
    r"designer|pm|product manager|head of [a-z ]+|vp [a-z ]+|lead|director)\b",
    re.I)


def title_hint(bio: str) -> str:
    hits = TITLE_RE.findall(bio or "")
    seen, out = set(), []
    for h in hits:
        k = h.lower()
        if k not in seen:
            seen.add(k)
            out.append(h)
    return ", ".join(out[:3])


def main() -> None:
    ap = argparse.ArgumentParser(description="Enrich YC companies from GitHub (free)")
    ap.add_argument("--details", default=os.path.join(OUT_DIR, "company_details.json"))
    ap.add_argument("--max-members", type=int, default=10)
    ap.add_argument("--limit", type=int, help="only process first N orgs")
    ap.add_argument("--flush-every", type=int, default=25)
    args = ap.parse_args()

    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        log("[github] WARNING: no GITHUB_TOKEN -- capped at 60 req/hr.")
        log("[github] Create one (no scopes needed): https://github.com/settings/tokens")

    if not os.path.exists(args.details):
        raise SystemExit(f"{args.details} not found -- run extract_details.py first.")

    companies = [c for c in json.load(open(args.details)) if c.get("github_url")]
    if args.limit:
        companies = companies[:args.limit]

    log(f"[github] {len(companies)} companies with a GitHub org, "
        f"up to {args.max_members} members each")

    rows: list[dict] = []
    last = 0
    for i, c in enumerate(companies, 1):
        org = org_of(c["github_url"])
        if not org:
            continue
        try:
            members = members_of(org, token, args.max_members)
        except Exception as e:
            log(f"[github] {org}: {e}")
            continue

        for m in members:
            login = m.get("login")
            if not login:
                continue
            try:
                p = profile(login, token)
            except Exception as e:
                log(f"[github] {login}: {e}")
                continue
            if not p:
                continue
            rows.append({
                "company_name": c.get("name"),
                "batch": c.get("batch"),
                "github_org": org,
                "login": login,
                "person_name": p.get("name"),
                "email": p.get("email"),
                "company_field": p.get("company"),
                "title_hint": title_hint(p.get("bio")),
                "location": p.get("location"),
                "blog": p.get("blog"),
                "twitter_username": p.get("twitter_username"),
                "followers": p.get("followers"),
                "public_repos": p.get("public_repos"),
                "hireable": p.get("hireable"),
                "profile_url": p.get("html_url"),
                "joined": (p.get("created_at") or "")[:10],
                "company_website": c.get("website"),
                "ceo_name": c.get("ceo_name"),
                "ceo_linkedin": c.get("ceo_linkedin"),
            })

        if i - last >= args.flush_every or i == len(companies):
            last = i
            write_outputs("github_people", rows, COLS, quiet=True)
            log(f"[github] {i:>4}/{len(companies)} orgs -> {len(rows):>5} people "
                f"({sum(1 for r in rows if r['email'])} with email)  [checkpoint]")

    write_outputs("github_people", rows, COLS)
    log(f"[github] {len(rows)} people | "
        f"{sum(1 for r in rows if r['email'])} public emails | "
        f"{sum(1 for r in rows if r['person_name'])} real names")


if __name__ == "__main__":
    main()
