#!/usr/bin/env python3
"""
Find people at a company through a search engine instead of LinkedIn.

The LinkedIn People tab is the step that gets accounts restricted: it needs a
login, it is rate limited hard, and it costs one page load per company plus one
per profile. A search engine already indexed the same profiles, and its result
title carries everything the People tab gave us:

    "Brian Le - Software Engineer @ Stripe | LinkedIn"
     ^name      ^headline                     ^company confirmed
    https://www.linkedin.com/in/brianql        ^profile URL

One query returns ~10 people. 150 companies is ~150 queries rather than 1,500
LinkedIn page loads, and LinkedIn is never contacted at all.

Backends:

  google_cse  Google Programmable Search JSON API - the recommended one.
              Official and sanctioned, 100 queries/day free then $5/1000.
              Needs GOOGLE_CSE_KEY and GOOGLE_CSE_CX (create a Programmable
              Search engine set to search the whole web).

  ddg         DuckDuckGo HTML. No key, useful for a handful of ad-hoc lookups,
              but it is scraping rather than an API - do not point volume at
              it. Use google_cse for real runs.

    from search_people import search_people
    search_people("Stripe", role="software engineer", limit=10)
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.parse
import urllib.request

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

# "Brian Le - Software Engineer @ Stripe | LinkedIn"
TITLE_RE = re.compile(r"^(?P<name>[^-|]{2,60}?)\s+[-–]\s+(?P<headline>.+?)(?:\s*\|\s*LinkedIn.*)?$")

PROFILE_RE = re.compile(r"https?://(?:[a-z]{2,3}\.)?linkedin\.com/in/([^/?#\s]+)", re.I)


def _get(url: str, timeout: int = 20) -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read().decode("utf-8", "replace")
    except Exception:
        return ""


def _parse_title(title: str, url: str) -> dict | None:
    """Split a SERP title into name + headline; drop anything unusable."""
    title = re.sub(r"\s+", " ", (title or "").strip())
    m = PROFILE_RE.search(url or "")
    if not m:
        return None
    slug = m.group(1).lower()

    t = TITLE_RE.match(title)
    if t:
        name = t.group("name").strip()
        headline = t.group("headline").strip()
    else:
        name = title.split("|")[0].strip()
        headline = ""

    # A title that is just "LinkedIn" or a slug is not a person.
    if not name or name.lower() in ("linkedin", "sign up", "join linkedin"):
        return None

    return {
        "name": name,
        "headline": headline,
        "url": f"https://www.linkedin.com/in/{slug}/",
        "slug": slug,
    }


def _query(company: str, role: str) -> str:
    q = f'site:linkedin.com/in "{company}"'
    if role:
        q += f' "{role}"'
    return q


def search_google_cse(company: str, role: str, limit: int) -> list[dict]:
    """Official Google Programmable Search JSON API."""
    key = os.getenv("GOOGLE_CSE_KEY")
    cx = os.getenv("GOOGLE_CSE_CX")
    if not (key and cx):
        raise SystemExit(
            "google_cse backend needs GOOGLE_CSE_KEY and GOOGLE_CSE_CX.\n"
            "  1. API key:  https://developers.google.com/custom-search/v1/introduction\n"
            "  2. Engine:   https://programmablesearchengine.google.com/  "
            "(set it to search the entire web)\n"
            "Free tier is 100 queries/day, then $5 per 1000.")

    out: list[dict] = []
    # The API returns 10 per call; page with `start` if more are wanted.
    for start in range(1, limit + 1, 10):
        params = urllib.parse.urlencode({
            "key": key, "cx": cx, "q": _query(company, role),
            "num": min(10, limit - len(out)), "start": start,
        })
        body = _get("https://www.googleapis.com/customsearch/v1?" + params)
        if not body:
            break
        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            break
        if "error" in data:
            raise SystemExit(f"Google CSE error: {data['error'].get('message')}")
        items = data.get("items") or []
        for it in items:
            p = _parse_title(it.get("title", ""), it.get("link", ""))
            if p and p["slug"] not in {x["slug"] for x in out}:
                p["source"] = "google_cse"
                out.append(p)
        if len(items) < 10 or len(out) >= limit:
            break
    return out[:limit]


def search_ddg(company: str, role: str, limit: int) -> list[dict]:
    """DuckDuckGo HTML. Ad-hoc use only - no key, but not an API either."""
    from parsel import Selector

    url = "https://html.duckduckgo.com/html/?" + urllib.parse.urlencode(
        {"q": _query(company, role)})
    sel = Selector(_get(url, timeout=25))

    out: list[dict] = []
    for r in sel.xpath('//div[contains(@class,"result__body")]'):
        title = " ".join(x.strip() for x in
                         r.xpath('.//a[contains(@class,"result__a")]//text()').getall())
        href = r.xpath('.//a[contains(@class,"result__a")]/@href').get() or ""
        m = re.search(r"uddg=([^&]+)", href)
        real = urllib.parse.unquote(m.group(1)) if m else href
        p = _parse_title(title, real)
        if p and p["slug"] not in {x["slug"] for x in out}:
            p["source"] = "ddg"
            out.append(p)
        if len(out) >= limit:
            break
    return out


BACKENDS = {"google_cse": search_google_cse, "ddg": search_ddg}


def search_people(company: str, role: str = "software engineer",
                  limit: int = 10, backend: str = "google_cse",
                  delay: float = 0) -> list[dict]:
    """
    People at `company` matching `role`, from a search engine.

    Returns [{name, headline, url, slug, source}]. LinkedIn is never contacted.
    """
    fn = BACKENDS.get(backend)
    if not fn:
        raise SystemExit(f"unknown backend {backend!r}; choose from {list(BACKENDS)}")
    res = fn(company, role, limit)
    if delay:
        time.sleep(delay)
    return res
