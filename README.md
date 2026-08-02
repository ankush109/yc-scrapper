# YC company + people scraper

| Script | What it does | Cost |
|---|---|---|
| `yc_scrape.py` | Every YC company + founder/CEO profiles, filterable by industry / tag / region / status / batch | free |
| `enrich_apollo.py` | ~N people per company via Apollo's official API — title, LinkedIn URL, past employers, verified email | Apollo credits |
| `enrich_linkedin.py` | Full LinkedIn profile behind each founder's URL — career history, education, about, contact panel | free, but burns a LinkedIn account |

Everything is stdlib-only (no pip installs) **except** `enrich_linkedin.py`, which
needs Playwright — see [§3](#3-linkedin-profiles).

## 1. Companies + founders

```bash
python3 yc_scrape.py --list-facets                 # every filterable value + counts
python3 yc_scrape.py                               # all ~6,107 companies
python3 yc_scrape.py --founders                    # + founder/CEO records
python3 yc_scrape.py --industry B2B --tag AI --status Active --founders
```

Filters are repeatable. Within a facet they OR, across facets they AND:

```bash
--industry B2B --tag AI --tag SaaS     # B2B AND (AI OR SaaS)
```

Available facets (from `--list-facets`):

- **industry** (9) — B2B, Consumer, Healthcare, Fintech, Industrials, Real Estate and Construction, Education, Government
- **tags** (333) — SaaS, Artificial Intelligence, Developer Tools, Generative AI, Machine Learning, E-commerce, Analytics, …
- **regions** (103), **status** (4: Active/Inactive/Acquired/Public), **batch** (50)

Outputs `out/companies.{json,csv}` and, with `--founders`, `out/founders.{json,csv}`.

Founder records come from YC's own published company pages — name, title, **LinkedIn URL**, bio.
Coverage on a test batch: 474/478 founders had a LinkedIn URL (99%).

## 2. Apollo enrichment

```bash
export APOLLO_API_KEY=...

python3 enrich_apollo.py --limit 5                     # sanity check
python3 enrich_apollo.py --per-company 10              # people, no emails
python3 enrich_apollo.py --per-company 10 --reveal     # unlock emails (SPENDS CREDITS)
python3 enrich_apollo.py --titles "ceo,cto,head of engineering"
```

Leadership titles (CEO / CTO / founder) are queried **first** so they always land in
the per-company quota; remaining slots fill from `--titles`.

Two-stage by design, because Apollo prices them differently:

1. **search** — returns name, title, seniority, LinkedIn URL, employment history, location.
   Emails come back masked as `email_not_unlocked@…` (blanked in output).
2. **`--reveal`** — calls the enrichment endpoint per person to unlock a verified email.
   This is what consumes credits, so it is opt-in.

Writes `out/people.{json,csv}`.

### Rate limits

Defaults match Apollo's **free tier**: 50 req/min, 600 req/day. The daily counter
persists to `.apollo_usage.json`, so a restart won't blow through the cap — when the
cap is hit the run exits cleanly and resumes from cache next day. On a paid plan:

```bash
--rpm 200 --rpd 6000
```

Budgeting: roughly **2 search calls per company**, plus 1 reveal call per person if
`--reveal`. So 10 people/company with reveal ≈ 12 calls/company → ~50 companies/day
on the free tier.

## 3. LinkedIn profiles

Stage 1 already gives you a `founder_linkedin` URL for ~99% of founders. This stage
follows it and scrapes the profile itself, via the
[`linkedin_scraper`](https://github.com/joeyism/linkedin_scraper) package (Playwright,
async). Setup, once:

```bash
pip3 install -r requirements-linkedin.txt
playwright install chromium
python3 create_linkedin_session.py     # browser opens, you log in by hand
```

Then:

```bash
python3 enrich_linkedin.py --limit 5                # sanity check
python3 enrich_linkedin.py --batch "Winter 2025"    # subset by YC batch
python3 enrich_linkedin.py --delay 12 --headed      # slower, watch it work
```

Writes `out/linkedin_people.{json,csv,xlsx}` — current title and employer, the full
experience and education history, about text, open-to-work flag, and any email /
website / Twitter the person published in their contact panel.

**Read this before running it at scale.** Apollo and GitHub are sanctioned APIs;
this one is not. LinkedIn's User Agreement prohibits automated scraping, and their
anti-bot layer escalates with volume — checkpoints, CAPTCHAs, then restriction of
the logged-in account. So:

- Use a throwaway account, never your real one. The session file is plain-text
  credentials (gitignored — keep it that way).
- **One profile is 13 page loads**, not one: the scraper visits `/details/experience`,
  `/details/education`, `/details/interests`, `/details/contact-info` and eight
  accomplishment sections (certifications, honors, publications, patents, courses,
  projects, languages, organizations). Budget ~40s per profile before `--delay`.
- `out/founders.json` holds 10,722 unique profile URLs. Scraping all of them is
  ~139,000 page requests and ~6 days of continuous driving — no account survives that.
  This is a `--batch`-scoped tool; treat a few hundred profiles as the practical ceiling
  per account.
- A checkpoint/CAPTCHA aborts the run immediately rather than retrying through it,
  as does `--max-failures` consecutive errors. If that fires, wait it out — don't
  restart straight away.
- Profiles are cached, so resuming costs nothing.

## Caching

- `cache/` — YC company detail pages
- `cache_apollo/` — Apollo search + match responses
- `cache_linkedin/` — one JSON per scraped LinkedIn profile

All make reruns nearly free and let interrupted runs resume. Delete to force refetch.

## Notes

- The Algolia search key is injected server-side into `window.AlgoliaOpts` and rotates,
  so it's read live each run rather than hardcoded. If YC restructures the page,
  `fetch_algolia_key()` raises with a pointer to what to re-inspect.
- Pagination is sharded by batch because Algolia caps results at ~1000 per query and
  the index holds ~6.1k companies.
- YC's `robots.txt` disallows `/companies?*` (filtered listing URLs); `/companies/<slug>`
  detail pages are allowed, and that's all this fetches.
- LinkedIn URLs come from YC's published founder data and from Apollo's licensed person
  records. Stages 1–2 never touch LinkedIn itself; `enrich_linkedin.py` (opt-in, §3) does,
  against LinkedIn's User Agreement and at the cost of the account you log in with.
- Apollo is the data controller for contact data and handles opt-out/suppression. You are
  the sender of record for anything you mail — CAN-SPAM and GDPR obligations are yours.
