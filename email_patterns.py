#!/usr/bin/env python3
"""
Per-domain email format store.

Knowing that acme.com uses first.last turns email finding from "probe eight
guesses" into "construct one address and confirm it". That 8x reduction is the
only reason SMTP verification is viable at all from a single IP, so this store
is the load-bearing part of the whole email pipeline -- not the verifier.

Coverage compounds. The store is seeded once from out/emails.json (addresses
enrich_web.py already found published on company websites), and thereafter
every confirmed address from any source writes back into it: LinkedIn contact
panels, portfolio sites, verified SMTP hits. A domain solved for one employee
makes the other four nearly free, and reruns start from everything learned so
far.

Stored at out/email_patterns.json as:

    {"acme.com": {"pattern": "first.last", "source": "web",
                  "evidence": "jane.doe@acme.com", "learned_at": "..."}}

Usage:
    python3 email_patterns.py --seed        # build from out/emails.json
    python3 email_patterns.py --stats       # coverage report
"""

from __future__ import annotations

import argparse
import json
import os
import re
import time
import unicodedata

from yc_scrape import OUT_DIR, log

STORE_PATH = os.path.join(OUT_DIR, "email_patterns.json")

# Ordered by how often they turn up at small companies, so a caller that walks
# this list top-down and stops at the first accepted address spends ~3-4 probes
# instead of the full set.
PATTERNS = [
    "first.last",
    "first",
    "flast",
    "firstlast",
    "first.l",
    "f.last",
    "first_last",
    "last",
    "firstl",
    "last.first",
    "lastfirst",
]

# Sources ranked by trustworthiness; a better source overwrites a worse one.
SOURCE_RANK = {"smtp": 4, "contact_info": 3, "portfolio": 3, "web": 2, "guess": 0}

# Patterns built from a single name token. These still get *tried* -- plenty of
# small companies really do use first@ -- but a hit on one must never teach the
# store, because it is not evidence of a convention.
#
# Observed live: probing Abdullah Mohamed at breadfast.com fell through to
# mohamed@breadfast.com, which exists but belongs to some other Mohamed. That
# hit overwrote the correct first.last pattern with "last", after which every
# subsequent employee resolved to that one stranger's mailbox, labelled
# "verified". Surnames and first names are shared; conventions are not.
AMBIGUOUS_PATTERNS = {"first", "last"}


def normalise(part: str) -> str:
    """
    Fold a name fragment to the ASCII letters an address can contain.

    "Giedrė" -> "giedre", "O'Brien" -> "obrien". Returns "" if nothing survives
    (e.g. a name written entirely in a non-Latin script), which callers treat
    as "cannot build an address for this person".
    """
    if not part:
        return ""
    decomposed = unicodedata.normalize("NFKD", part)
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return re.sub(r"[^a-z]", "", stripped.lower())


def render(pattern: str, first: str, last: str) -> str:
    """Build a local part. Returns "" when the pattern needs a piece we lack."""
    f, l = normalise(first), normalise(last)
    if not f:
        return ""
    if pattern in ("first",):
        return f
    if pattern in ("last",) and l:
        return l
    if not l:
        return ""
    return {
        "first.last": f"{f}.{l}",
        "flast": f"{f[0]}{l}",
        "firstlast": f"{f}{l}",
        "first.l": f"{f}.{l[0]}",
        "f.last": f"{f[0]}.{l}",
        "first_last": f"{f}_{l}",
        "firstl": f"{f}{l[0]}",
        "last.first": f"{l}.{f}",
        "lastfirst": f"{l}{f}",
    }.get(pattern, "")


def infer_pattern(email_or_local: str, first: str, last: str) -> str | None:
    """
    Work out which convention produced an address, given whose it is.

    This is what shape_of() in enrich_web.py can't do: shape_of reports the
    punctuation ("first.last") without knowing which token is the first name,
    so it can't tell first.last from last.first. Here we have the name, so we
    render every pattern and look for the one that matches.
    """
    local = (email_or_local or "").split("@")[0].strip().lower()
    if not local:
        return None
    for pattern in PATTERNS:
        candidate = render(pattern, first, last)
        if candidate and candidate == local:
            return pattern
    return None


# --------------------------------------------------------------------------- #
# store

def load_store(path: str = STORE_PATH) -> dict:
    if not os.path.exists(path):
        return {}
    try:
        return json.load(open(path))
    except json.JSONDecodeError:
        return {}


def save_store(store: dict, path: str = STORE_PATH) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(store, f, indent=1, sort_keys=True, ensure_ascii=False)
    os.replace(tmp, path)


def pattern_for(domain: str, store: dict) -> str | None:
    entry = store.get((domain or "").lower())
    return entry.get("pattern") if entry else None


def learn(store: dict, domain: str, email: str, first: str, last: str,
          source: str = "smtp") -> str | None:
    """
    Record the convention a confirmed address implies.

    Only overwrites an existing entry when the new evidence comes from a source
    we trust at least as much, so a website guess can't clobber an SMTP-verified
    pattern.
    """
    domain = (domain or "").lower()
    pattern = infer_pattern(email, first, last)
    if not domain or not pattern:
        return None

    # A single-token *probe* hit proves a mailbox exists, not whose it is - that
    # is how mohamed@breadfast.com got mistaken for two different colleagues.
    # A published address is different: it was found next to a named person
    # (a company site listing john@acme.com for founder John Smith), so the
    # match is evidence rather than a coincidence. Most small companies really
    # do use first@, and refusing to learn that loses the majority of the store.
    if pattern in AMBIGUOUS_PATTERNS and source == "smtp":
        return None

    existing = store.get(domain)
    if existing and SOURCE_RANK.get(source, 0) < SOURCE_RANK.get(existing.get("source", ""), 0):
        return existing.get("pattern")

    store[domain] = {
        "pattern": pattern,
        "source": source,
        "evidence": email,
        "learned_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    return pattern


def seed_from_web_emails(store: dict, path: str | None = None) -> int:
    """
    Bootstrap from out/emails.json.

    Only the personal rows are usable, and only those enrich_web.py managed to
    tie to a founder name -- a bare address with nobody attached says nothing
    about the convention.
    """
    path = path or os.path.join(OUT_DIR, "emails.json")
    if not os.path.exists(path):
        log(f"[patterns] {path} not found -- run enrich_web.py first")
        return 0

    learned = 0
    for row in json.load(open(path)):
        if row.get("email_type") != "personal":
            continue
        name = (row.get("matched_founder") or "").strip()
        parts = name.split()
        if len(parts) < 2:
            continue
        if learn(store, row.get("domain", ""), row.get("email", ""),
                 parts[0], parts[-1], source="web"):
            learned += 1
    return learned


def main() -> None:
    ap = argparse.ArgumentParser(description="Manage the per-domain email pattern store.")
    ap.add_argument("--seed", action="store_true", help="seed from out/emails.json")
    ap.add_argument("--stats", action="store_true", help="show coverage")
    args = ap.parse_args()

    store = load_store()

    if args.seed:
        n = seed_from_web_emails(store)
        save_store(store)
        log(f"[patterns] learned {n} patterns -> {len(store)} domains in store")

    if args.stats or not args.seed:
        from collections import Counter
        by_pattern = Counter(e["pattern"] for e in store.values())
        by_source = Counter(e.get("source", "?") for e in store.values())
        log(f"[patterns] {len(store)} domains")
        for p, n in by_pattern.most_common():
            log(f"           {p:12} {n}")
        log(f"[patterns] sources: {dict(by_source)}")


if __name__ == "__main__":
    main()
