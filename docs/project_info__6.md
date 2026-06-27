# Scraping Project — Codebase Overview (Final Report)

## Summary
This codebase is a Python ETL pipeline that starts from **GunBroker seller/store data**, then:
1) normalizes/deduplicates sellers into store candidates (Phase 3),
2) **discovers and verifies each store’s official website domain** using multi-source scoring + optional SeleniumBase/Human-in-the-loop (Phase 4),
3) extracts and verifies **email/lead contacts** for those sites using Apollo + on-site HTML scraping + MX+SMTP checks (Phase 5),
4) exports results into **volume-segmented CSV files** and a “needs manual review” queue (Phase 6).

Execution is controlled by `pipeline/run_pipeline.py`, and the pipeline relies heavily on **CSV handoffs** (intermediate CSVs) and **checkpoint JSON** files to resume expensive steps.

## Architecture
**Primary pattern:** staged ETL with file-based contracts (CSV/JSON) between phases.

**Entry point**
- `pipeline/run_pipeline.py`: orchestrates phases 3–6 by spawning each phase script in order (via `subprocess.run`).

**Subsystems**
- **Scraping (seed data)**
  - `scraper_phase1.py`: crawls `stores.gunbroker.com` listing pages, extracts store slugs and follows redirect pages to get `seller_id`, producing `sellers_phase1.csv`.
  - `scraper_phase2.py`: uses SeleniumBase UC mode to visit each GunBroker seller search URL and extract the **item count** (pagination/count parsing), producing `gunbroker_stores.csv`.
- **Pipeline**
  - `pipeline/phase3_cleaner.py`: normalizes store names and resolves duplicates into a “cleaned stores” CSV.
  - `pipeline/phase4_domain_finder.py`: discovers candidate domains, scores them by visiting sites and matching name/gun-context signals; writes a verified master CSV and a manual-review queue.
  - `pipeline/phase5_enricher.py`: extracts emails/leads from websites, uses Apollo to find decision makers and reveal personal emails, and verifies emails by MX+SMTP probing.
  - `pipeline/phase6_output.py`: reads enriched results and splits them into volume bucket outputs + flagged CSV.

**Technology stack**
- Python + CLI scripts
- `requests` + `BeautifulSoup` for HTML fetching/parsing
- `seleniumbase` for interactive/stealth browsing in Cloudflare-heavy cases
- `duckduckgo_search` + scraped Bing for discovery
- `dnspython` for MX lookup
- `smtplib` SMTP “rcpt” verification
- `python-dotenv` loading `.env` for API keys and run configuration

## Directory Structure
```
project-root/
├── scraper_phase1.py                 — collect seller/store slugs + seller_id → sellers_phase1.csv
├── scraper_phase2.py                 — SeleniumBase scrape item counts → gunbroker_stores.csv
├── pipeline/
│   ├── run_pipeline.py              — runs phases 3–6 sequentially
│   ├── config.py                    — .env-driven configuration + thresholds + file paths
│   ├── phase3_cleaner.py           — normalize/dedupe → intermediate/cleaned_stores.csv
│   ├── phase4_domain_finder.py     — multi-source domain discovery + scoring → intermediate/stores_with_domains.csv (+ manual review)
│   ├── phase5_enricher.py           — email/lead extraction + Apollo + SMTP verify → intermediate/enriched_stores.csv
│   ├── phase6_output.py             — volume segmentation CSV exports → output/*.csv
│   ├── review_server.py            — local web UI to confirm domains (stamps USER_CONFIRMED)
│   ├── auto_confirm.py            — automated 6-signal strict confirmation → stamps HIGH+USER_CONFIRMED
│   └── revalidate_high.py        — re-score previously HIGH rows and demote if cap rules fail
├── intermediate/
│   ├── cleaned_stores.csv
│   ├── stores_with_domains.csv
│   └── enriched_stores.csv        — expected Phase 5 output
├── output/
│   ├── needs_manual_review.csv    — pending Phase 4 human confirmations
│   └── *.csv                         — Phase 6 volume buckets
├── downloaded_files/               — SeleniumBase driver/lock state
└── .env                            — API keys + runtime settings
```

## Key Abstractions

### Pipeline Orchestrator (run_pipeline)
- **File**: `pipeline/run_pipeline.py` (top-level)
- **Responsibility**: runs Phase 3–6 as separate processes; supports `--from`, `--to`, `--only`.
- **Interface**: CLI args only; no exported functions intended for import.
- **Lifecycle**: run once per pipeline invocation.
- **Used by**: developer/operator.

**Meaning / why it matters:** it intentionally isolates phases so failures are contained and long stages don’t kill the whole run—each phase is restartable.

---

### Central Configuration (config.py)
- **File**: `pipeline/config.py`
- **Responsibility**: loads `.env`, defines API keys, thresholds/volume segments, domain-exclusion lists, and canonical paths for intermediate/output CSVs.
- **Key values**
  - `MIN_ITEMS`, `VOLUME_SEGMENTS`
  - Domain scoring thresholds: `DOMAIN_SCORE_HIGH`, `DOMAIN_SCORE_MEDIUM`
  - CAPTCHA wait windows and “HIGH_REQUIRES_ONE_OF” identity cap rule signals
- **Lifecycle**: imported by all pipeline phases.
- **Used by**: phases 3–6 and supporting scripts.

**Non-obvious behavior:** `config.py` creates `intermediate/` and `output/` directories at import time, so import order can have side effects.

---

### Store Cleaning & Deduplication (phase3_cleaner)
- **File**: `pipeline/phase3_cleaner.py`
- **Responsibility**: normalize store names (for dedup), deduplicate duplicates, and apply “low volume” and “unknown count” flags.
- **Key logic**
  - `normalise_name()` strips suffixes and lowercases for comparison.
  - Dedupe rule:
    - same normalized name + same seller_id → keep the row with highest `num_items`
    - same normalized name + different seller IDs → both kept, marked `NEEDS_VERIFICATION`
  - Flags:
    - `LOW_VOLUME` if `0 <= num_items < MIN_ITEMS`
    - `UNKNOWN_COUNT` if `num_items == -1`
- **Lifecycle**: reads `gunbroker_stores.csv` and writes `intermediate/cleaned_stores.csv`.
- **Used by**: Phase 4.

**Design intent:** it keeps ambiguity (multiple seller IDs) instead of collapsing, because Phase 4’s domain verification needs that extra context.

---

### Domain Discovery + Verification (phase4_domain_finder)
- **File**: `pipeline/phase4_domain_finder.py`
- **Responsibility**: find candidate domains from multiple sources, then verify them by scoring the homepage content.
- **Pipeline outputs**
  - `intermediate/stores_with_domains.csv` (master; HIGH confidence rows)
  - `output/needs_manual_review.csv` (MEDIUM/LOW candidates for human)
- **Discovery sources**
  - Tier 1 (fast/no browser): GunBroker store external links, DDG, Bing scrape, variations, YellowPages
  - Tier 2 (slow/browser): GunBroker profile/listing + Cloudflare interactive waiting
  - It also supports an interactive “browser search” path that asks the user to confirm the correct site.
- **Verification scoring (requests-based)**
  - Adds points for:
    - slug/name identity matches (e.g., `SLUG_MATCH`, `NAME_EXACT_MATCH`)
    - `FULLNAME_IN_TITLE`, `FULLNAME_IN_BODY`
    - gun-context keyword presence (`GUN_CONTEXT`)
    - SSL / live content length
    - multi-source confirmation signals
  - Rejects candidates if:
    - parked-for-sale signals
    - redirects into marketplace-only domains
    - blocked/Cloudflare challenge pages
- **Non-obvious invariant:** HIGH confidence is constrained by an **identity cap rule** (`HIGH_REQUIRES_ONE_OF`), preventing auto-accepting domains that coincidentally match via weak signals.
- **Lifecycle / resume behavior:** uses `phase4_checkpoint.json` (checkpoint exists under `intermediate/` parent) and rewrites master CSV and review CSV to support resuming.

---

### Manual Domain Confirmation UI (review_server)
- **File**: `pipeline/review_server.py`
- **Responsibility**: provides a local web UI to confirm (or reject) domains that Phase 4 couldn’t confidently classify.
- **Key behavior**
  - POST `/confirm` stamps `confidence=HIGH`, sets `website` to the chosen domain, and appends `USER_CONFIRMED` + `MANUAL_REVIEW_HTML` into `verification_reasons`.
  - POST `/reject` stamps `MANUAL_REJECTED`.
- **Data coupling:** reads/writes `pipeline/config.DOMAINS_CSV` which is `intermediate/stores_with_domains.csv`.

**Meaning:** this UI is the “human exception handler” to convert uncertain MEDIUM rows into reliable HIGH records.

---

### Automated Confirmation & Revalidation
#### Auto-confirm
- **File**: `pipeline/auto_confirm.py`
- **Responsibility**: re-fetch and apply 6 strict signals to stamp HIGH automatically:
  1. evidence the domain came from a real external search source (not only `variation`)
  2. exact slug or exact name matches (URL spelling identity)
  3. store name in `<title>`
  4. store name in body text
  5. gun-context keyword threshold (2+)
  6. clean page (not dead/parked/marketplace redirect/CAPTCHA)
- **Used to**: convert MEDIUM manual review rows into HIGH when they pass strict rules.

#### Revalidate HIGH
- **File**: `pipeline/revalidate_high.py`
- **Responsibility**: re-run scoring on existing HIGH rows to enforce the “cap rule” and demote rows that no longer pass stricter identity requirements.
- **Non-obvious behavior:** BLOCKED pages aren’t automatically demoted to LOW; they’re demoted to MEDIUM so Phase 4 can retry with browser-based methods.

---

### Email/Lead Enrichment (phase5_enricher)
- **File**: `pipeline/phase5_enricher.py`
- **Responsibility**: extract emails from websites and enrich decision-maker identity.
- **Core steps**
  1. Skip enrichment if:
     - no domain
     - `marketplace_only=True`
     - MX lookup fails
  2. Use Apollo to find decision-maker:
     - title-based search strategies (operational vs owner titles depending on `num_items`)
     - reveals personal emails (`reveal_personal_emails=True`)
  3. If Apollo yields insufficient leads:
     - scrape site HTML for emails
     - apply deobfuscation for common patterns like `[at]` / `[dot]`
     - navigate “contact/about/team” links discovered on the site
  4. Verify each candidate email via SMTP:
     - MX resolution (`dnspython`)
     - `smtplib` connect to MX and use `rcpt(email)` to categorize as accepted/graylisted/rejected
  5. Pick the “best” lead based on role/title heuristics and personalization.
- **Performance/cost control**
  - `CreditTracker` attempts to budget Apollo/Instantly/Vibe keys (Instantly/Vibe keys exist in config, but this file mainly uses Apollo + SMTP).
  - Per-run caches exist for MX, SMTP results, and live HTTP checks.
- **File outputs**
  - `intermediate/enriched_stores.csv` (incrementally written every 5 stores)

**Design intent:** it treats website crawling as a fallback, and uses Apollo when it expects enough signal (especially for larger stores).

---

### Final Output Builder (phase6_output)
- **File**: `pipeline/phase6_output.py`
- **Responsibility**: transform enriched records into final schema and create volume bucket CSVs.
- **Key output behavior**
  - `listing_hours = round(num_items × 11 / 60)` using `ROUND_HALF_UP`
  - Flags are minimal:
    - `LOW_VOLUME` if `< MIN_ITEMS`
    - `MARKETPLACE_ONLY` if `marketplace_only=True` or website is empty
  - Writes:
    - `output/low_volume.csv`
    - `output/mid_volume.csv`
    - `output/high_volume.csv`
    - `output/very_high_volume.csv`
    - `output/max_volume.csv`
    - `output/flagged_below_threshold.csv` for `< MIN_ITEMS`

---

## Data Flow

1. **Phase 1/2 data capture**
   - `scraper_phase1.py` crawls stores pages → `sellers_phase1.csv` with `store_name`, `store_slug`, `seller_id`, `store_url`.
   - `scraper_phase2.py` visits each seller search URL (via SeleniumBase) → extracts `num_items` → `gunbroker_stores.csv`.

2. **Phase 3 normalization**
   - `pipeline/phase3_cleaner.py` reads `gunbroker_stores.csv` and emits `intermediate/cleaned_stores.csv`.
   - Applies dedupe/flag rules and preserves ambiguous duplicates with `NEEDS_VERIFICATION`.

3. **Phase 4 domain discovery & verification**
   - `pipeline/phase4_domain_finder.py` reads `intermediate/cleaned_stores.csv`.
   - For each active store (`num_items >= 25`), it:
     - collects candidate domains from multiple sources,
     - scores each domain by fetching the homepage and extracting content matches,
     - sets `confidence` HIGH vs MEDIUM, and writes:
       - master HIGH CSV (`intermediate/stores_with_domains.csv`)
       - manual queue (`output/needs_manual_review.csv`)
   - Optional: interactive confirmation through `review_server.py`.

4. **Manual/auto confirmation loop (optional)**
   - `pipeline/review_server.py` provides UI to stamp `USER_CONFIRMED` and force HIGH.
   - `pipeline/auto_confirm.py` optionally auto-confirms MEDIUM rows using strict 6-signal validation.
   - `pipeline/revalidate_high.py` re-checks previously HIGH rows.

5. **Phase 5 email enrichment**
   - `pipeline/phase5_enricher.py` reads the domain master (`intermediate/stores_with_domains.csv`, via `config.DOMAINS_CSV`).
   - For each HIGH store with a website:
     - scrape emails and/or Apollo decision-maker lookup,
     - verify via MX+SMTP,
     - write `intermediate/enriched_stores.csv`.

6. **Phase 6 segmentation**
   - `pipeline/phase6_output.py` reads enriched CSV and writes `output/` volume buckets + flagged CSV.

## Non-Obvious Behaviors & Design Decisions

- **Human-in-the-loop is a first-class part of the pipeline**
  - Phase 4 includes an interactive “browser search” mode and provides a full web review server to stamp confirmation.

- **Identity safety via a “cap rule”**
  - The system prevents false positives by requiring at least one strong identity signal (slug/name/fullname in title/body) before auto-accepting HIGH.

- **Ambiguous duplicates preserved in Phase 3**
  - Instead of collapsing duplicates, Phase 3 keeps multiple seller IDs for the same cleaned store name, because later domain discovery may differ per seller context.

- **BLOCKED pages are treated specially**
  - In revalidation and scoring, Cloudflare/CAPTCHA is not simply treated as “wrong domain”; it often routes back to MEDIUM for browser retry.

- **Output confidence semantics**
  - Phase 4’s confidence governs whether records are auto-added to the master HIGH dataset or sent to review.
  - Phase 5 does not strictly “disqualify” a store for missing an email; Phase 6 intentionally treats email absence as “none”, not a rejection flag.

## Module Reference (one-liners)
| File | Purpose |
|---|---|
| `scraper_phase1.py` | Crawls GunBroker stores listing pages and resolves each store’s `seller_id` |
| `scraper_phase2.py` | Uses SeleniumBase to extract `num_items` from GunBroker seller search pages |
| `pipeline/run_pipeline.py` | Orchestrates phases 3–6 as separate scripts |
| `pipeline/config.py` | Central configuration and path/threshold constants |
| `pipeline/phase3_cleaner.py` | Normalize & dedupe store rows; flag low volume; produce `intermediate/cleaned_stores.csv` |
| `pipeline/phase4_domain_finder.py` | Multi-source candidate domain discovery + scoring + human/manual review flow |
| `pipeline/review_server.py` | Web UI for confirming/rejecting domains; stamps `USER_CONFIRMED` |
| `pipeline/auto_confirm.py` | Strict automated confirmation via 6 required signals |
| `pipeline/revalidate_high.py` | Re-score previously HIGH rows and demote if cap rules fail |
| `pipeline/phase5_enricher.py` | Extract/verify emails and enrich decision-maker contact with Apollo + SMTP verification |
| `pipeline/phase6_output.py` | Final segmentation of enriched CSV into volume buckets under `output/` |

## Suggested Reading Order
1. `pipeline/run_pipeline.py` — execution order and operational assumptions
2. `pipeline/config.py` — paths, thresholds, and domain scoring constants
3. `pipeline/phase3_cleaner.py` — dedupe + flag invariants that downstream phases assume
4. `pipeline/phase4_domain_finder.py` — the most complex logic: discovery + scoring + confidence semantics
5. `pipeline/review_server.py` and `pipeline/auto_confirm.py` — how human/automation convert MEDIUM to HIGH
6. `pipeline/phase5_enricher.py` — email extraction + Apollo + SMTP verification
7. `pipeline/phase6_output.py` — output schema and segmentation behavior
