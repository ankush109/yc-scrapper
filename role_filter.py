#!/usr/bin/env python3
"""
Classify a LinkedIn headline into a role family.

The People tab returns whoever LinkedIn surfaces first, which at a consumer
company is mostly customer support, ops, and warehouse staff. Filtering to
engineers before spending probe budget or profile loads on them is the single
cheapest quality win in the pipeline.

Headline-only classification, deliberately: it is the one field the People tab
gives us for free, so filtering happens before any per-person page load.

    classify("Software Engineer @FinacPlus | Golang | Node Js")  -> "engineer"
    classify("CX at Breadfast")                                  -> "support"
    classify("Fleet Specialist & Logistics Management")          -> "other"

Seniority is not filtered: intern through VP all count as "engineer" as long as
the role is an engineering one.
"""

from __future__ import annotations

import re

# Anything here means engineering, at any level. Ordered longest-first at match
# time so "sales engineer" is seen before bare "engineer".
ENGINEER = [
    "software engineer", "software developer", "swe", "sde", "sdet",
    "backend", "back end", "back-end", "frontend", "front end", "front-end",
    "full stack", "fullstack", "full-stack",
    "web developer", "mobile developer", "android developer", "ios developer",
    "devops", "sre", "site reliability", "platform engineer", "infrastructure engineer",
    "data engineer", "machine learning engineer", "ml engineer", "ai engineer",
    "research engineer", "systems engineer", "embedded engineer", "firmware",
    "security engineer", "qa engineer", "test engineer", "automation engineer",
    "engineering manager", "head of engineering", "vp of engineering", "vp engineering",
    "director of engineering", "cto", "chief technology officer",
    "tech lead", "technical lead", "staff engineer", "principal engineer",
    "programmer", "developer", "engineer",
]

# Checked BEFORE the engineer list. A "customer support engineer" is support,
# and a "sales engineer" is sales - both would otherwise match "engineer".
NOT_ENGINEER = [
    "customer support", "customer success", "customer service", "customer experience",
    "technical support", "support specialist", "support engineer", "support executive",
    "support associate", "support agent", "helpdesk", "help desk", "service desk",
    "sales engineer", "solutions engineer", "solution engineer", "pre-sales",
    "presales", "field engineer", "implementation engineer",
    "account executive", "account manager", "business development",
    "recruiter", "talent acquisition", "human resources", "hr ",
    "operations executive", "ops executive", "warehouse", "logistics", "fleet",
    "delivery", "rider", "driver", "cashier", "store manager", "retail",
    "civil engineer", "mechanical engineer", "electrical engineer",
    "chemical engineer", "industrial engineer", "process engineer",
]

# Short tokens that only count as engineering when standing alone, so "cxo"
# doesn't match "cx" and "sdet" doesn't match "sde".
STANDALONE = {"swe", "sde", "sdet", "sre", "cto", "cx"}

SUPPORT_MARKERS = ("support", "customer", "cx", "helpdesk", "service desk", "success")


def _has(haystack: str, needle: str) -> bool:
    """Substring match, but word-bounded for short ambiguous tokens."""
    if needle.strip() in STANDALONE:
        return re.search(rf"\b{re.escape(needle.strip())}\b", haystack) is not None
    return needle in haystack


def classify(headline: str) -> str:
    """
    Return "engineer", "support", or "other".

    Returns "other" for an empty headline rather than guessing - callers that
    filter on "engineer" then skip the person, which is the safe default.
    """
    h = f" {(headline or '').lower()} "
    if not h.strip():
        return "other"

    for term in NOT_ENGINEER:
        if _has(h, term):
            return "support" if any(m in term for m in SUPPORT_MARKERS) else "other"

    for term in sorted(ENGINEER, key=len, reverse=True):
        if _has(h, term):
            return "engineer"

    return "support" if any(_has(h, m) for m in SUPPORT_MARKERS) else "other"


def is_engineer(headline: str) -> bool:
    return classify(headline) == "engineer"
