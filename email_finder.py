#!/usr/bin/env python3
"""
Work email finder -- the Apollo-style guess-and-confirm layer.

Given a person's name and their employer's domain, work out the address:

    find_email("Jane", "Doe", "acme.com")
        -> {"email": "jane.doe@acme.com", "confidence": "verified", ...}

Three stages. Pattern first, because it is what makes the rest affordable:

  1. pattern   ask email_patterns for the domain's known convention. One known
               convention collapses eight guesses into one address.
  2. generate  otherwise build candidates ordered by real-world frequency, so a
               caller that stops at the first accepted address spends ~3-4
               probes rather than the full set.
  3. verify    confirm via the selected backend.

Verification backends (`--verify` / `backend=`):

  none   generate only, never touch the network. Zero risk, results are guesses.
  smtp   ask the domain's own mail server. Connect to its MX on port 25, EHLO /
         MAIL FROM / RCPT TO, read the reply code, QUIT. Execution stops before
         DATA, so no message is ever sent.
  api    adapter for a paid verifier (Hunter/ZeroBounce/NeverBounce). Stubbed;
         see verify_api() for the shape.

THROUGHPUT, read before running smtp at scale
---------------------------------------------
Repeated RCPT probes from one residential IP look exactly like a directory
harvest attack, because at the protocol level they are one. Google -- 84% of
active YC domains -- answers with `421 Try again later` once the invalid-address
ratio from an IP gets high, then stops answering. The undocumented threshold is
somewhere in the tens-to-low-hundreds of probes per day from a cold IP.

So this module is built to spend as few probes as possible rather than to go
fast: permanent caching (no address probed twice, ever), stop at the first
accepted address, a catch-all decoy before any real candidate, and a governor
that widens spacing as deferrals appear and halts the run outright on a streak.
Raising throughput is a matter of improving pattern coverage, not of loosening
these -- or of moving to the `api` backend, which is a warmed, accountable IP
pool and the supported way to scale.

Usage:
    python3 email_finder.py --test "Jane Doe" acme.com --verify none
    python3 email_finder.py --test "Jane Doe" acme.com --verify smtp \
        --mail-from you@yourdomain.com
"""

from __future__ import annotations

import argparse
import json
import os
import re
import smtplib
import socket
import subprocess
import time

from yc_scrape import HERE, log
from email_patterns import (
    AMBIGUOUS_PATTERNS,
    PATTERNS,
    infer_pattern,
    load_store,
    learn,
    normalise,
    pattern_for,
    render,
    save_store,
)

CACHE_DIR = os.path.join(HERE, "cache_email")
USAGE_PATH = os.path.join(HERE, ".email_usage.json")

# Reply codes. Anything else is treated as unknown rather than guessed at.
OK_CODES = {250, 251}
DEAD_CODES = {550, 551, 553, 554, 501}
DEFER_CODES = {421, 450, 451, 452}

VALID, INVALID, UNKNOWN = "valid", "invalid", "unknown"

DOMAIN_RE = re.compile(r"^(?:https?://)?(?:www\.)?([^/?#:]+)", re.I)

# Hosts that mean "this domain does not run its own mail we can question"
_PARKED = ("localhost", "example.com", "invalid")


# --------------------------------------------------------------------------- #
# domain + MX

def domain_of(url: str) -> str:
    """'https://www.Acme.com/careers?x=1' -> 'acme.com'"""
    m = DOMAIN_RE.match((url or "").strip())
    if not m:
        return ""
    dom = m.group(1).lower().strip(".")
    return dom if "." in dom and not dom.endswith(_PARKED) else ""


def _cache_path(domain: str) -> str:
    safe = "".join(c if c.isalnum() or c in "-._" else "_" for c in domain)[:150]
    return os.path.join(CACHE_DIR, f"{safe}.json")


def cache_load(domain: str) -> dict:
    path = _cache_path(domain)
    if not os.path.exists(path):
        return {}
    try:
        return json.load(open(path))
    except json.JSONDecodeError:
        return {}


def cache_save(domain: str, data: dict) -> None:
    os.makedirs(CACHE_DIR, exist_ok=True)
    path = _cache_path(domain)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
    os.replace(tmp, path)


def mx_hosts(domain: str) -> list[str]:
    """MX hostnames, best priority first. Shells out to dig to stay dep-free."""
    cache = cache_load(domain)
    if "mx" in cache:
        return cache["mx"]

    hosts: list[tuple[int, str]] = []
    try:
        out = subprocess.run(
            ["dig", "+short", "+time=3", "+tries=2", "MX", domain],
            capture_output=True, text=True, timeout=15,
        ).stdout
        for line in out.strip().splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0].isdigit():
                hosts.append((int(parts[0]), parts[1].rstrip(".")))
    except Exception as e:
        log(f"[email] MX lookup failed for {domain}: {e}")

    result = [h for _, h in sorted(hosts)]
    cache["mx"] = result
    cache["provider"] = provider_of(result)
    cache_save(domain, cache)
    return result


_web_email_index: dict | None = None


def _published_domains() -> dict:
    """
    company_slug -> mail domain, from addresses already found on company sites.

    A published address is definitive: whatever domain it sits on is where that
    company receives mail, no inference required.
    """
    global _web_email_index
    if _web_email_index is not None:
        return _web_email_index

    _web_email_index = {}
    path = os.path.join(os.path.dirname(_cache_path("x")), "..", "out", "emails.json")
    path = os.path.normpath(path)
    if os.path.exists(path):
        try:
            for row in json.load(open(path)):
                slug = row.get("company_slug")
                dom = (row.get("email") or "").split("@")[-1].lower()
                # Strip the www./mail. style subdomains enrich_web lets through
                dom = re.sub(r"^(www|mail|mfa|smtp)\.", "", dom)
                if slug and dom and slug not in _web_email_index:
                    _web_email_index[slug] = dom
        except (json.JSONDecodeError, OSError):
            pass
    return _web_email_index


def final_domain(url: str, timeout: int = 8) -> str:
    """Where a website actually lands, following redirects. '' on failure."""
    if not url:
        return ""
    try:
        import urllib.request
        req = urllib.request.Request(
            url, method="HEAD",
            headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                                   "AppleWebKit/537.36 Chrome/120 Safari/537.36"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return domain_of(resp.geturl())
    except Exception:
        return ""


def alt_domains(domain: str) -> list[str]:
    """
    Plausible sibling domains for a company whose site domain takes no mail.

    Covers the two common shapes: a startup on a novelty TLD that runs mail on
    the .com, and a "get<brand>.com" marketing site whose mail lives on the
    bare brand.
    """
    if not domain or "." not in domain:
        return []
    stem, _, tld = domain.partition(".")
    out = []
    if tld != "com":
        out.append(f"{stem}.com")
    for prefix in ("get", "try", "use", "join", "the"):
        if stem.startswith(prefix) and len(stem) > len(prefix) + 2:
            bare = stem[len(prefix):]
            out.extend([f"{bare}.com", f"{bare}.{tld}"])
    return [d for d in dict.fromkeys(out) if d != domain]


_directory: dict | None = None

# alt_tld entries are excluded by default: "the .com has MX" only proves
# somebody owns it, and that somebody is usually a different company
# (anywhere.fm -> anywhere.com). Emailing those reaches strangers.
TRUSTED_SOURCES = ("published_email", "website", "redirect")


def load_directory(min_confidence: str = "medium") -> dict:
    """
    slug -> row from out/company_domains.json, built by build_domain_directory.

    Pre-resolved for every YC company, so a run does no DNS of its own.
    """
    global _directory
    if _directory is not None:
        return _directory

    _directory = {}
    path = os.path.join(HERE, "out", "company_domains.json")
    if not os.path.exists(path):
        return _directory

    rank = {"high": 3, "medium": 2, "low": 1, "none": 0}
    floor = rank.get(min_confidence, 2)
    try:
        for row in json.load(open(path)):
            if (row.get("mail_domain")
                    and row.get("source") in TRUSTED_SOURCES
                    and rank.get(row.get("confidence"), 0) >= floor):
                _directory[row["slug"]] = row
    except (json.JSONDecodeError, OSError):
        pass
    return _directory


def resolve_mail_domain(website: str, slug: str = "",
                        allow_alt_tld: bool = False) -> dict:
    """
    Work out where a company actually receives mail.

    domain_of(website) is right about 96% of the time. This handles the rest:
    companies that rebranded (fampay.in -> famapp.in), marketing sites that
    take no mail, and novelty TLDs whose mail runs on the .com.

    Returns {domain, source, confidence}. An empty domain means don't guess
    addresses for this company at all -- better a blank cell than five
    confidently wrong addresses on a domain that bounces.
    """
    site_dom = domain_of(website)

    # 0. the prebuilt directory, if build_domain_directory.py has been run
    if slug:
        row = load_directory().get(slug)
        if row:
            return {"domain": row["mail_domain"], "source": row["source"],
                    "confidence": row["confidence"]}

    # 1. an address we have actually seen for this company settles it
    if slug:
        known = _published_domains().get(slug)
        if known:
            return {"domain": known, "source": "published_email", "confidence": "high"}

    # 2. the website domain, if it takes mail at all
    if site_dom and mx_hosts(site_dom):
        return {"domain": site_dom, "source": "website", "confidence": "high"}

    # 3. follow the site: rebrands and aliases show up as a redirect
    landed = final_domain(website)
    if landed and landed != site_dom and mx_hosts(landed):
        return {"domain": landed, "source": "redirect", "confidence": "medium"}

    # 4. sibling domains that take mail. Off by default and rightly so: nearly
    # every .com has MX because somebody owns it, and that somebody is usually
    # an unrelated company (anywhere.fm -> anywhere.com). Opt in only if you
    # will treat the result as a lead to check, not an address to mail.
    if allow_alt_tld:
        for alt in alt_domains(site_dom):
            if mx_hosts(alt):
                return {"domain": alt, "source": "alt_tld", "confidence": "low"}

    return {"domain": "", "source": "none", "confidence": "none"}


def provider_of(hosts: list[str]) -> str:
    blob = " ".join(hosts).lower()
    if not blob:
        return "none"
    if "google" in blob or "googlemail" in blob:
        return "google"
    if "outlook" in blob or "microsoft" in blob or "office365" in blob:
        return "microsoft"
    if "zoho" in blob:
        return "zoho"
    if any(g in blob for g in ("proofpoint", "mimecast", "barracuda", "cisco")):
        return "gateway"
    return "other"


# --------------------------------------------------------------------------- #
# rate governor

class Governor:
    """
    Keeps probing slow enough to stay under an undocumented limit.

    Starts at `spacing` seconds between probes and widens whenever the mail
    server defers, since a deferral is the first sign of being throttled. A
    streak of them ends the run: pushing through 421s is what turns a soft
    throttle into a hard block.
    """

    def __init__(self, spacing: float = 5.0, max_streak: int = 3,
                 daily_cap: int = 150):
        self.spacing = spacing
        self.base_spacing = spacing
        self.max_streak = max_streak
        self.daily_cap = daily_cap
        self.streak = 0
        self.halted: str | None = None
        self._last = 0.0
        self.today, self.used = self._load_usage()

    def _load_usage(self) -> tuple[str, int]:
        today = time.strftime("%Y-%m-%d")
        if os.path.exists(USAGE_PATH):
            try:
                u = json.load(open(USAGE_PATH))
                if u.get("date") == today:
                    return today, int(u.get("probes", 0))
            except (json.JSONDecodeError, ValueError):
                pass
        return today, 0

    def _save_usage(self) -> None:
        with open(USAGE_PATH, "w") as f:
            json.dump({"date": self.today, "probes": self.used}, f)

    def allow(self) -> bool:
        if self.halted:
            return False
        if self.used >= self.daily_cap:
            self.halted = f"daily cap of {self.daily_cap} probes reached"
            return False
        return True

    def wait(self) -> None:
        gap = time.time() - self._last
        if gap < self.spacing:
            time.sleep(self.spacing - gap)
        self._last = time.time()
        self.used += 1
        self._save_usage()

    def record(self, status: str, deferred: bool) -> None:
        if deferred:
            self.streak += 1
            self.spacing = min(self.spacing * 2, 60.0)
            if self.streak >= self.max_streak:
                self.halted = (f"{self.streak} consecutive deferrals -- the server is "
                               "throttling this IP; stop for today")
        else:
            self.streak = 0
            self.spacing = max(self.base_spacing, self.spacing * 0.8)


# --------------------------------------------------------------------------- #
# verification backends

def verify_smtp(email: str, mx: list[str], mail_from: str,
                timeout: float = 15.0) -> tuple[str, str]:
    """
    Ask the domain's mail server whether a mailbox exists.

    Returns (status, detail). Never proceeds to DATA, so no mail is sent.
    """
    if not mx:
        return UNKNOWN, "no MX"

    helo = mail_from.split("@")[-1] or "localhost"
    host = mx[0]
    server = smtplib.SMTP(timeout=timeout)
    try:
        server.connect(host, 25)
        server.ehlo(helo)
        server.mail(mail_from)
        code, msg = server.rcpt(email)
        detail = f"{code} {msg.decode('utf-8', 'replace')[:80] if isinstance(msg, bytes) else msg}"

        if code in OK_CODES:
            return VALID, detail
        if code in DEAD_CODES:
            return INVALID, detail
        if code in DEFER_CODES:
            return UNKNOWN, detail
        return UNKNOWN, detail
    except (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError,
            socket.timeout, socket.error, OSError) as e:
        return UNKNOWN, f"{type(e).__name__}: {e}"
    except smtplib.SMTPException as e:
        return UNKNOWN, f"{type(e).__name__}: {e}"
    finally:
        try:
            server.quit()
        except Exception:
            pass


def verify_api(email: str) -> tuple[str, str]:
    """
    Paid-verifier adapter. Not implemented -- wire up when you have a key.

    Every provider has the same shape: GET/POST the address with an API key,
    read a status field back. Hunter returns result=deliverable|undeliverable|
    risky; ZeroBounce returns status=valid|invalid|catch-all|unknown. Map those
    onto VALID / INVALID / UNKNOWN and everything upstream keeps working, since
    this is the only place the backend is visible.
    """
    raise NotImplementedError(
        "api backend not configured. Set the provider key and map its status "
        "field onto VALID/INVALID/UNKNOWN here."
    )


def is_catch_all(domain: str, mx: list[str], mail_from: str,
                 gov: Governor) -> bool | None:
    """
    Does this domain accept mail for addresses that cannot exist?

    One decoy probe answers it, and the answer is cached forever. Worth
    spending: on a catch-all domain every other probe returns 250 regardless,
    so the remaining candidates are pure waste and any "verified" result would
    be a lie.
    """
    cache = cache_load(domain)
    if "catch_all" in cache:
        return cache["catch_all"]
    if not gov.allow():
        return None

    decoy = f"zz-no-such-user-9182734@{domain}"
    gov.wait()
    status, detail = verify_smtp(decoy, mx, mail_from)
    gov.record(status, status == UNKNOWN and "421" in detail)

    if status == UNKNOWN:
        return None  # inconclusive; don't cache a non-answer

    result = status == VALID
    cache["catch_all"] = result
    cache_save(domain, cache)
    return result


# --------------------------------------------------------------------------- #
# candidates + orchestration

def candidates(first: str, last: str, domain: str,
               pattern: str | None = None) -> list[str]:
    """Ordered addresses to try. A known pattern puts its address first."""
    if not normalise(first) or not domain:
        return []

    order = ([pattern] + [p for p in PATTERNS if p != pattern]) if pattern else PATTERNS
    out = []
    for p in order:
        local = render(p, first, last)
        if local:
            addr = f"{local}@{domain}"
            if addr not in out:
                out.append(addr)
    return out


def find_email(first: str, last: str, domain: str, *, backend: str = "none",
               mail_from: str = "", gov: Governor | None = None,
               store: dict | None = None, max_probes: int = 8) -> dict:
    """
    Resolve one person's work address.

    Returns {email, confidence, source, tried, detail}. Confidence is one of
    verified / pattern / guess / none -- never claims more than was established.
    """
    result = {"email": "", "confidence": "none", "source": "", "tried": 0,
              "detail": "", "pattern": ""}

    domain = domain.lower().strip()
    if not domain or not normalise(first):
        result["detail"] = "no domain or unusable name"
        return result

    store = load_store() if store is None else store
    known = pattern_for(domain, store)
    result["pattern"] = known or ""

    cands = candidates(first, last, domain, known)
    if not cands:
        result["detail"] = "no candidates could be built"
        return result

    # Generate-only: hand back the best guess, labelled as such.
    if backend == "none":
        result.update(email=cands[0], source="pattern" if known else "ranking",
                      confidence="pattern" if known else "guess")
        return result

    mx = mx_hosts(domain)
    if not mx:
        result.update(email=cands[0], confidence="guess", source="ranking",
                      detail="domain has no MX")
        return result

    gov = gov or Governor()

    # A catch-all domain answers 250 to everything, so verification is
    # meaningless there -- return the best guess and spend nothing more.
    if backend == "smtp":
        ca = is_catch_all(domain, mx, mail_from, gov)
        if ca:
            result.update(email=cands[0], confidence="guess", source="catch_all",
                          detail="domain accepts all addresses")
            return result
        if ca is None and gov.halted:
            result.update(email=cands[0], confidence="guess", source="ranking",
                          detail=gov.halted)
            return result

    # Load the cache only now: mx_hosts() and is_catch_all() both write to the
    # same file, so a dict read before them would clobber their keys on save.
    cache = cache_load(domain)
    probes = cache.setdefault("probes", {})

    exhausted = True   # every candidate came back a definite "no such user"

    for addr in cands[:max_probes]:
        if addr in probes:  # permanent cache: never re-probe
            status, detail = probes[addr]["status"], probes[addr].get("detail", "")
        else:
            if not gov.allow():
                result["detail"] = gov.halted or "probe budget exhausted"
                break
            gov.wait()
            if backend == "api":
                status, detail = verify_api(addr)
            else:
                status, detail = verify_smtp(addr, mx, mail_from)
            probes[addr] = {"status": status, "detail": detail,
                            "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
            cache_save(domain, cache)
            gov.record(status, status == UNKNOWN and "421" in detail)

        result["tried"] += 1

        if status == VALID:
            # A hit on a single-token candidate (first@ / last@) proves the
            # mailbox exists, not that it is this person's. mohamed@ at a
            # company with two Mohameds is a real inbox belonging to neither
            # of the people we asked about. Calling that "verified" is worse
            # than calling it a guess: it is a wrong address wearing a badge,
            # and it gets mailed with confidence.
            hit_pattern = infer_pattern(addr, first, last)
            if hit_pattern in AMBIGUOUS_PATTERNS:
                result.update(email=addr, confidence="ambiguous",
                              source="single_token_hit", detail=detail)
                return result

            result.update(email=addr, confidence="verified", source=backend,
                          detail=detail)
            learn(store, domain, addr, first, last, source="smtp")
            save_store(store)
            return result

        if status != INVALID:
            exhausted = False   # unknown/deferred: we did not actually rule it out

        if gov.halted:
            exhausted = False
            result["detail"] = gov.halted
            break
    else:
        if len(cands) > max_probes:
            exhausted = False   # candidates left untried below the probe cap

    # Every candidate was positively rejected by the server. Emitting the
    # top-ranked one anyway would put an address we KNOW bounces into the
    # sheet, dressed as a pattern match. Return nothing instead.
    if exhausted and result["tried"]:
        result.update(email="", confidence="none", source="exhausted",
                      detail=f"all {result['tried']} candidates rejected by the server")
        return result

    # Nothing confirmed. Fall back to a guess, but never to an address the
    # server already rejected - the top-ranked candidate is often exactly the
    # one we just proved does not exist.
    remaining = [c for c in cands if probes.get(c, {}).get("status") != INVALID]
    if not remaining:
        result.update(email="", confidence="none", source="exhausted",
                      detail=f"all {result['tried']} probed candidates rejected")
        return result

    # Only call it a pattern match if the domain's known convention is what we
    # are actually returning. If that address was ruled out, what is left is an
    # ordinary guess and should say so.
    from_pattern = bool(known) and remaining[0] == f"{render(known, first, last)}@{domain}"
    result.update(email=remaining[0], source="pattern" if from_pattern else "ranking",
                  confidence="pattern" if from_pattern else "guess")
    return result


def main() -> None:
    ap = argparse.ArgumentParser(description="Find a work email address.")
    ap.add_argument("--test", nargs=2, metavar=("FULLNAME", "DOMAIN"), required=True)
    ap.add_argument("--verify", choices=["none", "smtp", "api"], default="none")
    ap.add_argument("--mail-from", default="")
    ap.add_argument("--spacing", type=float, default=5.0)
    ap.add_argument("--daily-cap", type=int, default=150)
    args = ap.parse_args()

    if args.verify == "smtp" and not args.mail_from:
        raise SystemExit("--mail-from is required for smtp verification")

    name, domain = args.test
    parts = name.split()
    first, last = parts[0], (parts[-1] if len(parts) > 1 else "")

    gov = Governor(spacing=args.spacing, daily_cap=args.daily_cap)
    r = find_email(first, last, domain, backend=args.verify,
                   mail_from=args.mail_from, gov=gov)

    log(f"[email] {name} @ {domain}")
    log(f"        candidates : {candidates(first, last, domain, r['pattern'])[:5]}")
    for k in ("email", "confidence", "source", "pattern", "tried", "detail"):
        if r.get(k) != "":
            log(f"        {k:11}: {r[k]}")


if __name__ == "__main__":
    main()
