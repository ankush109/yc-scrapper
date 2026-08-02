#!/usr/bin/env python3
"""
Read LinkedIn's public profile/company data. No login, no session, no account.

LinkedIn embeds a JSON-LD block on the logged-out version of every profile and
company page - the same one Google indexes. It carries name, job titles,
employers, education, awards and description, which is more than the
logged-in scraper was pulling out of the rendered DOM.

Why this matters here: it does not touch your account. The logged-in scraper
cost a session restriction; this path cannot, because there is no session.

    from public_profile import fetch_profile, fetch_company
    fetch_profile("williamhgates")   -> {name, job_titles, works_for, ...}
    fetch_company("stripe")          -> {name, employees, description, ...}

Limits, honestly:
  * anonymous access is itself rate limited - LinkedIn starts serving the
    authwall after a handful of profile views from one IP. `authwalled` in the
    result says so; treat it as "stop for a while", not "retry harder".
  * no employee lists. Finding who works somewhere still needs the logged-in
    People tab or a licensed source like Apollo. This enriches URLs you
    already have (YC publishes ~10.7k founder profile URLs).
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

LD_RE = re.compile(r'<script type="application/ld\+json">(.*?)</script>', re.S)


def _get(url: str, timeout: int = 20) -> tuple[int, str]:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-US,en;q=0.9",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception:
        return 0, ""


def _graph(body: str) -> list[dict]:
    """Every node in the page's JSON-LD @graph."""
    out = []
    for block in LD_RE.findall(body):
        try:
            d = json.loads(block)
        except json.JSONDecodeError:
            continue
        out.extend(d.get("@graph", [d]))
    return out


def _names(v) -> str:
    """worksFor/alumniOf are lists of objects, single objects, or strings."""
    if isinstance(v, list):
        return " | ".join(x.get("name", "") if isinstance(x, dict) else str(x)
                          for x in v if x)
    if isinstance(v, dict):
        return v.get("name", "")
    return str(v or "")


def _sections(body: str) -> dict:
    """
    Parse the public page's HTML sections.

    Anchored on `data-section` attributes (experience, educationsDetails,
    summary, websites) rather than CSS classes: the public page ships
    Tailwind-style utility classes that change, while these hooks have stayed
    put. This is also where the public path beats the logged-in scraper -
    experience and education are on the same page, not behind a second
    navigation to /details/experience.
    """
    from parsel import Selector
    sel = Selector(body)
    out = {}

    out["name"] = (sel.xpath("//h1/text()").get() or "").strip()

    def rows(section: str) -> list[str]:
        items = sel.xpath(f"//section[@data-section='{section}']//li")
        vals = []
        for it in items:
            parts = [t.strip() for t in it.xpath(".//text()").getall() if t.strip()]
            # collapse the "2000 / - Present / 26 years" fragments into one row
            if parts:
                vals.append(" ".join(parts))
        return vals

    exp = rows("experience")
    edu = rows("educationsDetails")
    out["experience"] = " | ".join(exp)[:1500]
    out["experience_count"] = len(exp)
    out["education"] = " | ".join(edu)[:800]

    summary = [t.strip() for t in
               sel.xpath("//section[@data-section='summary']//text()").getall()
               if t.strip()]
    out["summary"] = " ".join(summary)[:2000]

    sites = sel.xpath("//section[@data-section='websites']//a/@href").getall()
    out["websites"] = ", ".join(dict.fromkeys(sites))[:500]

    return out


def fetch_profile(slug: str, delay: float = 0) -> dict:
    """Public profile data for a /in/<slug>. Empty name means nothing usable."""
    url = f"https://www.linkedin.com/in/{slug}/"
    status, body = _get(url)
    if delay:
        time.sleep(delay)

    out = {"slug": slug, "url": url, "http": status, "authwalled": False,
           "name": "", "headline": "", "job_titles": "", "works_for": "",
           "alumni_of": "", "location": "", "description": "", "awards": "",
           "languages": "", "same_as": "",
           "experience": "", "experience_count": 0, "education": "",
           "summary": "", "websites": ""}

    if "authwall" in body.lower() or status in (401, 403, 999):
        out["authwalled"] = True
        return out

    for node in _graph(body):
        if node.get("@type") != "Person":
            continue
        addr = node.get("address") or {}
        out.update(
            name=node.get("name") or "",
            headline=node.get("disambiguatingDescription") or "",
            job_titles=_names(node.get("jobTitle")),
            works_for=_names(node.get("worksFor")),
            alumni_of=_names(node.get("alumniOf")),
            location=", ".join(x for x in [addr.get("addressLocality"),
                                           addr.get("addressRegion"),
                                           addr.get("addressCountry")] if x),
            description=(node.get("description") or "")[:2000],
            awards=_names(node.get("awards"))[:500],
            languages=_names(node.get("knowsLanguage"))[:200],
            same_as=_names(node.get("sameAs"))[:500],
        )
        break

    # HTML sections carry experience/education/websites that the JSON-LD does
    # not, and cost nothing extra - same response body.
    try:
        out.update(_sections(body))
    except Exception:
        pass
    return out


def fetch_company(slug: str, delay: float = 0) -> dict:
    """Public company data for a /company/<slug>."""
    url = f"https://www.linkedin.com/company/{slug}/"
    status, body = _get(url)
    if delay:
        time.sleep(delay)

    out = {"slug": slug, "url": url, "http": status, "authwalled": False,
           "name": "", "employees": None, "description": "", "slogan": "",
           "location": "", "same_as": ""}

    if "authwall" in body.lower() or status in (401, 403, 999):
        out["authwalled"] = True
        return out

    for node in _graph(body):
        if node.get("@type") != "Organization":
            continue
        addr = node.get("address") or {}
        emp = node.get("numberOfEmployees") or {}
        out.update(
            name=node.get("name") or "",
            employees=emp.get("value") if isinstance(emp, dict) else emp,
            description=(node.get("description") or "")[:2000],
            slogan=node.get("slogan") or "",
            location=", ".join(x for x in [addr.get("addressLocality"),
                                           addr.get("addressRegion"),
                                           addr.get("addressCountry")] if x),
            same_as=_names(node.get("sameAs"))[:300],
        )
        break
    return out
