#!/usr/bin/env python3
"""
Pull the full company record out of already-cached YC pages.

yc_scrape.py --founders caches every company detail page but only extracts
founders from it. Those pages also carry the company's GitHub / LinkedIn /
Twitter / Crunchbase links, founding year, city, YC partner, news items and
launches. This reads the cache and emits all of it -- zero network requests.

Usage:
    python3 extract_details.py

Writes out/company_details.{xlsx,csv,json}.
"""

from __future__ import annotations

import glob
import json
import os

from yc_scrape import CACHE_DIR, OUT_DIR, log, parse_company_page, write_outputs

COLS = [
    "name", "slug", "batch", "status", "team_size", "year_founded",
    "ceo_name", "ceo_title", "ceo_linkedin",
    "num_founders", "founder_names", "founder_linkedins", "founder_twitters",
    "website", "github_url", "linkedin_url", "twitter_url", "cb_url", "fb_url",
    "city", "country", "location", "yc_partner",
    "num_jobs", "num_news", "num_launches",
    "latest_news_title", "latest_news_date", "latest_news_url",
    "launch_tagline", "one_liner", "long_description",
]

# Ranked -- the first title that matches wins the ceo_* columns.
CEO_HINTS = ("ceo", "chief executive")


def pick_ceo(founders: list[dict]) -> dict:
    """Prefer an explicit CEO title; fall back to the first founder listed."""
    for f in founders:
        if any(h in (f.get("title") or "").lower() for h in CEO_HINTS):
            return f
    return founders[0] if founders else {}


def row_from(props: dict) -> dict | None:
    c = props.get("company") or {}
    if not c.get("slug"):
        return None

    news = props.get("newsItems") or []
    launches = props.get("launches") or []
    jobs = props.get("jobPostings") or []
    partner = c.get("primary_group_partner") or {}
    latest = news[0] if news else {}

    founders = c.get("founders") or []
    ceo = pick_ceo(founders)

    return {
        "num_founders": len(founders),
        "founder_names": " | ".join(
            f.get("full_name") or "" for f in founders),
        "founder_linkedins": " | ".join(
            f.get("linkedin_url") or "" for f in founders),
        "founder_twitters": " | ".join(
            f.get("twitter_url") or "" for f in founders),
        "ceo_name": ceo.get("full_name"),
        "ceo_title": ceo.get("title"),
        "ceo_linkedin": ceo.get("linkedin_url"),
        "name": c.get("name"),
        "slug": c.get("slug"),
        "batch": c.get("batch_name") or c.get("batch"),
        "status": c.get("ycdc_status"),
        "team_size": c.get("team_size"),
        "year_founded": c.get("year_founded"),
        "website": c.get("website"),
        "github_url": c.get("github_url"),
        "linkedin_url": c.get("linkedin_url"),
        "twitter_url": c.get("twitter_url"),
        "cb_url": c.get("cb_url"),
        "fb_url": c.get("fb_url"),
        "city": c.get("city"),
        "country": c.get("country"),
        "location": c.get("location"),
        "yc_partner": partner.get("full_name"),
        "num_jobs": len(jobs),
        "num_news": len(news),
        "num_launches": len(launches),
        "latest_news_title": latest.get("title"),
        "latest_news_date": latest.get("date"),
        "latest_news_url": latest.get("url"),
        "launch_tagline": (launches[0].get("tagline") if launches else None),
        "one_liner": c.get("one_liner"),
        "long_description": c.get("long_description"),
    }


def main() -> None:
    files = sorted(glob.glob(os.path.join(CACHE_DIR, "*.html")))
    if not files:
        raise SystemExit("No cached pages. Run: python3 yc_scrape.py --founders")

    log(f"[details] parsing {len(files)} cached pages")
    rows, bad = [], 0
    for i, path in enumerate(files, 1):
        try:
            with open(path, encoding="utf-8") as f:
                props = parse_company_page(f.read())
        except Exception:
            props, bad = None, bad + 1
        if not props:
            bad += 1
            continue
        r = row_from(props)
        if r:
            rows.append(r)
        if i % 1000 == 0:
            log(f"[details] {i}/{len(files)}")

    write_outputs("company_details", rows, COLS)

    have = lambda k: sum(1 for r in rows if r.get(k))  # noqa: E731
    log(f"[details] {len(rows)} companies ({bad} unparseable)")
    log(f"[details] github={have('github_url')}  linkedin={have('linkedin_url')}  "
        f"twitter={have('twitter_url')}  crunchbase={have('cb_url')}  "
        f"founded={have('year_founded')}")


if __name__ == "__main__":
    main()
