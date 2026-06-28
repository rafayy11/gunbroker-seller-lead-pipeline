# GunBroker Seller Lead Pipeline

Python ETL pipeline for building a B2B lead dataset from GunBroker seller/store data. The project collects seller identities, measures marketplace listing volume, discovers official store websites, verifies domains, enriches contacts, and exports volume-segmented CSVs for outreach.

This repository intentionally excludes real scraped data, `.env` files, API caches, checkpoints, logs, browser state, and generated output files.

For setup, live-run requirements, manual Cloudflare handling, API keys, and Vibe key rotation, see [docs/user_guide.md](docs/user_guide.md).

## What It Does

The pipeline starts from public GunBroker seller/store pages and turns raw marketplace seller records into cleaned lead lists:

1. Scrapes GunBroker seller/store names, slugs, seller IDs, and store URLs.
2. Visits seller search pages with SeleniumBase to extract item counts.
3. Cleans and deduplicates sellers into normalized store candidates.
4. Finds likely official business domains from multiple search sources.
5. Scores and verifies domains using name, slug, title, body text, SSL, live-page, and gun-context signals.
6. Sends uncertain domains to a manual review queue or local review UI.
7. Enriches contacts using Apollo, Instantly, Vibe/Explorium, website scraping, DuckDuckGo search, MX lookup, and SMTP verification.
8. Outputs final CSVs grouped by listing-volume tiers.

## Main Entry Points

- `scraper_phase1.py`: crawls `stores.gunbroker.com/seller-stores`, extracts store slugs, follows redirect pages, and writes the Phase 1 seller seed data.
- `scraper_phase2.py`: opens GunBroker seller result pages with SeleniumBase UC mode and extracts item counts for each seller.
- `pipeline/run_pipeline.py`: orchestrates Phases 3 through 6 by running each phase script in order.
- `pipeline/review_server.py`: starts a local manual-review UI for confirming uncertain domain matches.
- `pipeline/auto_confirm.py`: promotes strict high-confidence domain matches without manual review.
- `pipeline/revalidate_high.py`: re-checks previously high-confidence domains under stricter rules.
- `pipeline/phase5_vibe_instantly_enricher.py`: optional extended contact enrichment using Instantly and round-robin Vibe/Explorium keys.

## Pipeline Flow

### Phase 1: Seller Discovery

`scraper_phase1.py` fetches GunBroker seller-store index pages, parses store cards, extracts store names and slugs, and follows redirect pages to recover seller IDs. It writes a seller seed CSV used by the next phase.

Important behavior:

- Uses `requests` and `BeautifulSoup`.
- Adds retry and delay logic.
- Saves progress so the crawl can resume.
- Produces fields such as `store_name`, `store_slug`, `seller_id`, and `store_url`.

Live note: a small request test from this environment reached `stores.gunbroker.com` but received HTTP 403 Forbidden. A clean IP or US VPN endpoint is required before a full Phase 1 run.

### Phase 2: Listing Count Scrape

`scraper_phase2.py` reads the Phase 1 seller file, opens each seller search URL in SeleniumBase UC mode, waits for the Angular-rendered page to load, handles Cloudflare challenges, and extracts the seller's item/listing count.

Output:

- `gunbroker_stores.csv` in the original working pipeline.

### Phase 3: Cleaning and Deduplication

`pipeline/phase3_cleaner.py` normalizes seller names and resolves duplicates. It strips suffixes, domains, punctuation, and spacing differences to create stable comparison keys.

Rules:

- Same normalized name and same seller ID: keep the best row.
- Same normalized name but different seller IDs: keep both and flag for verification.
- Low-volume sellers are flagged using `MIN_ITEMS`.
- Unknown counts are preserved instead of dropped.

Output:

- `intermediate/cleaned_stores.csv`.

### Phase 4: Domain Discovery and Verification

`pipeline/phase4_domain_finder.py` finds official websites for each store. It combines fast search-based discovery with slower browser fallback where needed.

Discovery sources include:

- GunBroker store pages.
- DuckDuckGo search.
- Bing scraping.
- Domain variations from seller names and slugs.
- YellowPages.
- GunBroker profile/listing pages through SeleniumBase.
- Optional browser-assisted search.

Domain scoring uses:

- Slug match.
- Exact name match.
- Full name in page title.
- Full name in body text.
- Gun/firearms/pawn context keywords.
- SSL and live-page signals.
- Multi-source agreement.
- Rejection rules for marketplaces, directories, parked domains, and blocked pages.

Outputs:

- `intermediate/stores_with_domains.csv`.
- `output/needs_manual_review.csv`.

### Manual and Automatic Review

`pipeline/review_server.py` runs a local web review tool. Operators can confirm or reject candidate domains. Confirmed rows are stamped as high confidence.

`pipeline/auto_confirm.py` applies strict automatic confirmation rules when enough independent evidence exists.

`pipeline/revalidate_high.py` re-scores high-confidence rows and demotes weak results that do not meet the identity requirements.

### Phase 5: Contact Enrichment

`pipeline/phase5_enricher.py` enriches verified store domains with contacts.

It can:

- Query Apollo for owner, founder, president, CEO, general manager, and manager-level contacts.
- Reveal personal/work emails where available.
- Crawl website home, contact, about, team, and staff pages.
- Deobfuscate common email formats.
- Extract emails from visible HTML.
- Verify domains with MX lookup.
- Probe email deliverability through SMTP.
- Generate and test generic email prefixes when no direct contact is found.

`pipeline/phase5_vibe_instantly_enricher.py` extends the same idea with Instantly and Vibe/Explorium enrichment.

Vibe/Explorium keys are read from `VIBE_KEY_1` through `VIBE_KEY_5` and rotated in round-robin order by the extended enricher.

Output:

- `intermediate/enriched_stores.csv`.
- Optional `intermediate/instantly_vibe_enriched_stores.csv`.

### Phase 6: Output Segmentation

`pipeline/phase6_output.py` converts enriched stores into outreach-ready files. It calculates estimated listing effort and splits rows into volume buckets.

Typical outputs:

- Low volume.
- Mid volume.
- High volume.
- Very high volume.
- Max volume.
- Manual/flagged rows.

## Resume and Checkpointing

Long-running phases use CSV handoffs and checkpoint JSON files. This design makes the pipeline restartable after Cloudflare challenges, API limits, network failures, or manual review pauses.

## Tech Stack

- Python
- Requests
- BeautifulSoup
- SeleniumBase UC mode
- Pandas
- DuckDuckGo/DDGS search
- dnspython
- SMTP verification
- Apollo API
- Instantly API
- Vibe/Explorium API
- File-based ETL with CSV and JSON checkpoints

## GitHub Safety Notes

Do not commit:

- `.env`
- API keys
- scraped lead CSVs
- generated `intermediate/` or `output/` directories
- checkpoint JSON files
- Selenium/browser profile data
- logs

Use `.env.example` as the safe template.

## Validation

Safe checks run on this public repo:

```bash
python3 scraper_phase2.py --help
python3 pipeline/run_pipeline.py --help
python3 check_sources.py
python3 -m compileall -q scraper_phase1.py scraper_phase2.py check_sources.py show_results.py pipeline
```

Live check attempted:

```bash
python3 -c "import scraper_phase1 as s; total=s.get_total_pages(); sellers=s.scrape_seller_list_page(1); print(total, len(sellers))"
```

The live request required network access outside the sandbox and then returned HTTP 403 from `stores.gunbroker.com`. Phase 2 was not run end-to-end because it requires a Phase 1 CSV, a headed browser, a US VPN, and manual Cloudflare handling.

## CV Summary

Built a Python ETL pipeline that scrapes GunBroker seller/store data, normalizes duplicate marketplace sellers, discovers and verifies official business domains, enriches decision-maker contacts using multiple APIs and website scraping, and exports volume-segmented B2B lead lists for outreach.
