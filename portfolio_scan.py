#!/usr/bin/env python3
"""
Mine a person's own site for their address.

People who won't put an email on LinkedIn will often publish one on their
portfolio, and a link to that portfolio is frequently in the LinkedIn contact
panel. Fetching it is free, robots-respecting, and touches nobody's rate limit,
so it runs before any guess-and-probe work.

This differs from enrich_web.py in one important way: that module deliberately
keeps only addresses on the *company's* domain, because it is looking for
corporate inboxes. A personal site legitimately shows a personal address, so
here any non-junk address counts -- with a preference for one whose local part
looks like the person's name over a generic hello@.

X/Twitter is handled here too, but only just. x.com serves a login wall to
unauthenticated requests and the Nitter mirrors are effectively dead, so there
is no reliable free read path. We record the handle (useful on its own) and
make one cheap attempt that will usually return nothing. Deliberately not
engineered further.
"""

from __future__ import annotations

import re
import time
import urllib.parse

from yc_scrape import http
from enrich_web import (
    EMAIL_RE,
    JUNK_DOMAINS,
    JUNK_SUFFIXES,
    ROLE_PREFIXES,
    robots_ok,
)
from email_patterns import normalise

# Pages worth trying on a personal site, in order.
PATHS = ["", "/about", "/contact", "/about-me", "/index.html"]

# Hosts that are never someone's portfolio
SOCIAL = (
    "linkedin.com", "x.com", "twitter.com", "facebook.com", "instagram.com",
    "youtube.com", "tiktok.com", "medium.com", "substack.com", "calendly.com",
)

X_RE = re.compile(r"(?:x|twitter)\.com/(?!home|share|intent)([A-Za-z0-9_]{2,15})", re.I)


def x_handle_from(urls) -> str:
    """Pull an @handle out of any x.com / twitter.com link."""
    for u in urls or []:
        m = X_RE.search(u or "")
        if m:
            return "@" + m.group(1)
    return ""


def is_portfolio(url: str) -> bool:
    u = (url or "").lower()
    return bool(u) and u.startswith(("http://", "https://")) \
        and not any(s in u for s in SOCIAL)


def clean_emails_any(text: str) -> set[str]:
    """
    Like enrich_web.clean_emails but not restricted to one domain.

    Same junk filtering -- bundled JS and tracking snippets are full of
    addresses that aren't addresses.
    """
    out = set()
    for raw in EMAIL_RE.findall(text or ""):
        e = raw.lower().strip(".,;:)")
        if e.count("@") != 1 or len(e) > 100:
            continue
        if e.endswith(JUNK_SUFFIXES):
            continue
        host = e.split("@")[-1]
        if host in JUNK_DOMAINS or any(host.endswith(j) for j in JUNK_SUFFIXES):
            continue
        out.add(e)
    return out


def score(email: str, first: str, last: str) -> int:
    """Rank candidates: the person's own name beats a generic inbox."""
    local = email.split("@")[0].lower()
    f, l = normalise(first), normalise(last)
    if f and l and f in local and l in local:
        return 3
    if (f and f in local) or (l and l in local):
        return 2
    if local in ROLE_PREFIXES:
        return 0
    return 1


def scan(urls, first: str = "", last: str = "", *, delay: float = 1.0,
         max_pages: int = 3) -> dict:
    """
    Fetch a person's site(s) and return the best address found.

    Returns {email, source_url, all}. Empty email if nothing usable turned up.
    """
    found: dict[str, str] = {}
    pages = 0

    for url in [u for u in (urls or []) if is_portfolio(u)]:
        parsed = urllib.parse.urlparse(url if "//" in url else "https://" + url)
        base = f"{parsed.scheme}://{parsed.netloc}"

        for path in PATHS:
            if pages >= max_pages:
                break
            target = base + path
            if not robots_ok(base, path or "/"):
                continue
            try:
                body = http(target, retries=1, timeout=10)
            except Exception:
                continue
            pages += 1
            time.sleep(delay)
            if not body:
                continue
            for e in clean_emails_any(body.decode("utf-8", "replace")):
                found.setdefault(e, target)

        if found:
            break  # first site that yields anything wins

    if not found:
        return {"email": "", "source_url": "", "all": ""}

    best = max(found, key=lambda e: (score(e, first, last), -len(e)))
    return {"email": best, "source_url": found[best], "all": ", ".join(sorted(found))}


def scan_x(handle: str, *, delay: float = 1.0) -> str:
    """
    One cheap attempt at a public X profile. Usually returns "".

    Kept because it costs one request and occasionally a bio does carry an
    address; not worth more than this given the login wall.
    """
    if not handle:
        return ""
    try:
        body = http(f"https://x.com/{handle.lstrip('@')}", retries=1, timeout=10)
        time.sleep(delay)
    except Exception:
        return ""
    if not body:
        return ""
    for e in clean_emails_any(body.decode("utf-8", "replace")):
        return e
    return ""
