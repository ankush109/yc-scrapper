# YC company + people scraper

Two stages, both stdlib-only (no pip installs):

| Script | What it does | Cost |
|---|---|---|
| `yc_scrape.py` | Every YC company + founder/CEO profiles, filterable by industry / tag / region / status / batch | free |
| `enrich_apollo.py` | ~N people per company via Apollo's official API — title, LinkedIn URL, past employers, verified email | Apollo credits |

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

## Caching

- `cache/` — YC company detail pages
- `cache_apollo/` — Apollo search + match responses

Both make reruns nearly free and let interrupted runs resume. Delete to force refetch.

## Notes

- The Algolia search key is injected server-side into `window.AlgoliaOpts` and rotates,
  so it's read live each run rather than hardcoded. If YC restructures the page,
  `fetch_algolia_key()` raises with a pointer to what to re-inspect.
- Pagination is sharded by batch because Algolia caps results at ~1000 per query and
  the index holds ~6.1k companies.
- YC's `robots.txt` disallows `/companies?*` (filtered listing URLs); `/companies/<slug>`
  detail pages are allowed, and that's all this fetches.
- LinkedIn is never scraped. LinkedIn URLs come from YC's published founder data and from
  Apollo's licensed person records.
- Apollo is the data controller for contact data and handles opt-out/suppression. You are
  the sender of record for anything you mail — CAN-SPAM and GDPR obligations are yours.
