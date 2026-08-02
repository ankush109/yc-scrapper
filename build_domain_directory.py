#!/usr/bin/env python3
"""
Build a directory of every YC company's mail domain.

One row per company: which domain its people's email addresses sit on, where
that conclusion came from, and how much to trust it. Downstream, email_finder
reads this instead of re-deriving the domain per run.

Four signals, strongest first:

  published_email  an address actually seen on the company's own site. The
                   domain of a real address is not an inference. This re-reads
                   the pages enrich_web.py already cached, but WITHOUT its
                   same-domain filter -- that filter discarded exactly the
                   evidence that reveals a different mail domain, e.g. a site
                   at foo.io publishing hello@foo.com.
  website          the website's domain has MX, so it receives mail. ~96%.
  redirect         the site redirects somewhere else that has MX (rebrands:
                   fampay.in -> famapp.in, sola-solutions.com -> sola.ai).
  alt_tld          a sibling domain has MX where the site domain has none
                   (.io -> .com, get<brand>.com -> <brand>.com). Weakest;
                   filter these out if you care about precision.

Companies where nothing holds get a blank domain rather than a guess -- a blank
cell beats five confident addresses on a domain that bounces.

Costs no requests beyond DNS, except a HEAD per company whose own domain has no
MX (~2%). The cached pages are already on disk.

Usage:
    python3 build_domain_directory.py                 # build/refresh
    python3 build_domain_directory.py --workers 24
    python3 build_domain_directory.py --stats         # report only
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from yc_scrape import HERE, OUT_DIR, log, write_outputs
from email_finder import domain_of, provider_of, final_domain, alt_domains
from portfolio_scan import clean_emails_any

SITE_CACHE = os.path.join(HERE, "cache")
DIRECTORY_PATH = os.path.join(OUT_DIR, "company_domains.json")

# A personal mailbox on a free host is never the company's mail domain.
FREE_HOSTS = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk", "hotmail.com",
    "outlook.com", "live.com", "msn.com", "icloud.com", "me.com", "mac.com",
    "protonmail.com", "proton.me", "aol.com", "gmx.com", "gmx.de", "mail.com",
    "zoho.com", "yandex.ru", "qq.com", "163.com", "126.com", "naver.com",
    "hey.com", "fastmail.com", "tutanota.com", "pm.me",
}

# Sending/marketing infrastructure that appears in page source but isn't the
# company's own mail domain.
INFRA_SUFFIXES = (
    "sentry.io", "wixpress.com", "sendgrid.net", "mailchimp.com", "hubspot.com",
    "intercom.io", "zendesk.com", "squarespace.com", "shopify.com", "wordpress.com",
    "cloudfront.net", "amazonaws.com", "googleapis.com", "gstatic.com",
)

SUBDOMAIN_RE = re.compile(r"^(www|mail|email|smtp|mfa|m|web|info)\.")

COLS = [
    "slug", "name", "batch", "status", "team_size", "industry",
    "website", "site_domain", "mail_domain", "source", "confidence",
    "provider", "evidence",
]


def normalise_host(host: str) -> str:
    return SUBDOMAIN_RE.sub("", (host or "").lower().strip(". "))


def usable_mail_host(host: str) -> bool:
    if not host or "." not in host:
        return False
    if host in FREE_HOSTS:
        return False
    if any(host == s or host.endswith("." + s) for s in INFRA_SUFFIXES):
        return False
    if re.search(r"\.(png|jpg|jpeg|gif|svg|webp|css|js|woff2?|ttf)$", host):
        return False
    return True


def scan_cached_sites() -> dict[str, tuple[str, str]]:
    """
    site domain -> (mail domain, evidence address), from already-cached pages.

    No filter on which domain the address sits on: that is the whole point.
    When a page shows several, the most frequent non-free host wins.
    """
    out: dict[str, tuple[str, str]] = {}
    if not os.path.isdir(SITE_CACHE):
        return out

    files = [f for f in os.listdir(SITE_CACHE)
             if f.startswith("site_") and f.endswith(".txt")]
    for fn in files:
        site_dom = fn[len("site_"):-len(".txt")].lower()
        try:
            with open(os.path.join(SITE_CACHE, fn), encoding="utf-8",
                      errors="replace") as f:
                text = f.read()
        except OSError:
            continue

        hosts: Counter = Counter()
        evidence: dict[str, str] = {}
        for addr in clean_emails_any(text):
            host = normalise_host(addr.split("@")[-1])
            if not usable_mail_host(host):
                continue
            hosts[host] += 1
            evidence.setdefault(host, addr)

        if not hosts:
            continue
        # Prefer the site's own domain when it appears at all; a company that
        # publishes both hello@theirs.com and a partner's address means the
        # former.
        best = site_dom if site_dom in hosts else hosts.most_common(1)[0][0]
        out[site_dom] = (best, evidence.get(best, ""))
    return out


def mx_of(domain: str) -> list[str]:
    """MX hostnames via dig. Deliberately not using email_finder's per-domain
    file cache here -- 6k tiny files is slower than just asking the resolver."""
    if not domain:
        return []
    try:
        out = subprocess.run(
            ["dig", "+short", "+time=3", "+tries=1", "MX", domain],
            capture_output=True, text=True, timeout=12).stdout
    except Exception:
        return []
    hosts = []
    for line in out.strip().splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit():
            hosts.append((int(parts[0]), parts[1].rstrip(".")))
    return [h for _, h in sorted(hosts)]


def resolve(company: dict, published: dict) -> dict:
    site_dom = domain_of(company.get("website") or "")
    row = {
        "slug": company.get("slug"),
        "name": company.get("name"),
        "batch": company.get("batch"),
        "status": company.get("status"),
        "team_size": company.get("team_size"),
        "industry": company.get("industry"),
        "website": company.get("website"),
        "site_domain": site_dom,
        "mail_domain": "", "source": "none", "confidence": "none",
        "provider": "", "evidence": "",
    }

    # 1. a real address beats every inference
    hit = published.get(site_dom)
    if hit and usable_mail_host(hit[0]):
        mx = mx_of(hit[0])
        if mx:
            row.update(mail_domain=hit[0], source="published_email",
                       confidence="high", provider=provider_of(mx),
                       evidence=hit[1])
            return row

    # 2. the site's own domain, if it takes mail
    if site_dom:
        mx = mx_of(site_dom)
        if mx:
            row.update(mail_domain=site_dom, source="website", confidence="high",
                       provider=provider_of(mx))
            return row

    # 3. rebrands show up as a redirect
    landed = final_domain(company.get("website") or "")
    if landed and landed != site_dom:
        mx = mx_of(landed)
        if mx:
            row.update(mail_domain=landed, source="redirect", confidence="medium",
                       provider=provider_of(mx), evidence=f"redirect from {site_dom}")
            return row

    # 4. sibling domain that does take mail
    for alt in alt_domains(site_dom):
        mx = mx_of(alt)
        if mx:
            row.update(mail_domain=alt, source="alt_tld", confidence="low",
                       provider=provider_of(mx), evidence=f"sibling of {site_dom}")
            return row

    return row


def report(rows: list[dict]) -> None:
    total = len(rows)
    resolved = [r for r in rows if r["mail_domain"]]
    by_source = Counter(r["source"] for r in rows)
    by_conf = Counter(r["confidence"] for r in rows)
    by_prov = Counter(r["provider"] for r in resolved)

    log(f"[domains] {len(resolved)}/{total} resolved "
        f"({100*len(resolved)/total:.1f}%)")
    for s, n in by_source.most_common():
        log(f"           {s:16} {n:5}  {100*n/total:5.1f}%")
    log(f"[domains] confidence: " +
        " | ".join(f"{k} {by_conf[k]}" for k in ("high", "medium", "low", "none")))
    log(f"[domains] providers: {dict(by_prov.most_common(6))}")

    # high-confidence is what you'd actually generate addresses against
    high = by_conf["high"]
    log(f"[domains] usable (high confidence): {high}/{total} "
        f"({100*high/total:.1f}%)")


def main() -> None:
    ap = argparse.ArgumentParser(description="Build the YC company mail-domain directory.")
    ap.add_argument("--companies", default=os.path.join(OUT_DIR, "company_details.json"))
    ap.add_argument("--workers", type=int, default=20)
    ap.add_argument("--limit", type=int, help="only first N companies (testing)")
    ap.add_argument("--stats", action="store_true", help="report on the existing directory")
    args = ap.parse_args()

    if args.stats:
        if not os.path.exists(DIRECTORY_PATH):
            raise SystemExit(f"{DIRECTORY_PATH} not found -- build it first.")
        report(json.load(open(DIRECTORY_PATH)))
        return

    companies = json.load(open(args.companies))
    if args.limit:
        companies = companies[:args.limit]

    log(f"[domains] re-scanning cached site pages (no same-domain filter)...")
    published = scan_cached_sites()
    log(f"[domains] {len(published)} sites published a usable address")

    log(f"[domains] resolving {len(companies)} companies with {args.workers} workers...")
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        rows = list(ex.map(lambda c: resolve(c, published), companies))

    write_outputs("company_domains", rows, COLS)
    report(rows)


if __name__ == "__main__":
    main()
