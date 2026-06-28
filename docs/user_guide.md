# User Guide

This project is a semi-automated GunBroker seller lead pipeline. It has two
scraping phases and four enrichment/output phases. Some phases are unattended;
the GunBroker browser phase can require a real user to solve Cloudflare in a
visible Chrome window.

## 1. Install

Use Python 3 and install the dependencies:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
seleniumbase install chrome
```

Create a local env file:

```bash
cp .env.example .env
```

Never commit `.env`, generated CSVs, checkpoints, cache files, browser profiles,
logs, or output folders.

## 2. End-to-End Flow

Run the pipeline in this order:

```bash
python3 scraper_phase1.py
python3 scraper_phase2.py --test 5
python3 scraper_phase2.py --resume
python3 pipeline/run_pipeline.py --from 3 --to 4
python3 pipeline/auto_confirm.py
python3 pipeline/revalidate_high.py
python3 pipeline/review_server.py
python3 pipeline/run_pipeline.py --from 5 --to 6
```

Use `--test` on Phase 2 before a full run. It proves that Chrome, VPN, and
Cloudflare handling work before spending time on the full seller list.

## 3. Phase 1: Seller Discovery

Command:

```bash
python3 scraper_phase1.py
```

What it does:

- Requests `https://stores.gunbroker.com/seller-stores/`.
- Reads seller-store index pages.
- Extracts store names, slugs, redirect URLs, and seller IDs.
- Writes `sellers_phase1.csv`.
- Saves progress to `phase1_progress.txt` while running.

Live test result from this environment:

- DNS/network worked only outside the sandbox.
- `stores.gunbroker.com` returned HTTP 403 Forbidden from the current IP.
- The full Phase 1 scrape therefore requires a clean network path, usually a US
  VPN endpoint or a different IP.

If Phase 1 keeps returning 403:

- Turn on a US VPN.
- Try a different US VPN server.
- Wait and retry if the IP was rate-limited.
- Keep the run slow; the script already uses request delays and retry backoff.

## 4. Phase 2: Listing Counts

Command:

```bash
python3 scraper_phase2.py --test 5
python3 scraper_phase2.py --resume
```

What it does:

- Reads `sellers_phase1.csv`.
- Opens each seller search URL with SeleniumBase UC mode.
- Extracts item counts from GunBroker's Angular-rendered search page.
- Writes `gunbroker_stores.csv`.
- Saves progress to `phase2_checkpoint.json`.

Requirements:

- Visible Chrome browser.
- US VPN connected before the run.
- A user available to solve Cloudflare/CAPTCHA if it appears.

The script attempts SeleniumBase's automatic CAPTCHA click first. If that does
not work, solve the challenge manually in the opened browser and let the script
continue.

## 5. Phases 3-6

The orchestrator runs enrichment after `gunbroker_stores.csv` exists:

```bash
python3 pipeline/run_pipeline.py
```

Useful partial runs:

```bash
python3 pipeline/run_pipeline.py --only 3
python3 pipeline/run_pipeline.py --from 4 --to 6
python3 pipeline/run_pipeline.py --only 6
```

Phase 3:

- Reads `gunbroker_stores.csv`.
- Normalizes store names.
- Deduplicates and flags ambiguous sellers.
- Writes `intermediate/cleaned_stores.csv`.

Phase 4:

- Searches for official business domains.
- Rejects marketplaces, directories, parked domains, and weak matches.
- Scores candidates with name/slug/content/gun-context signals.
- Writes `intermediate/stores_with_domains.csv`.
- Writes manual-review rows to `output/needs_manual_review.csv`.

Phase 5:

- Reads `intermediate/stores_with_domains.csv`.
- Uses Apollo where keys are configured.
- Scrapes websites for emails.
- Uses DuckDuckGo email search.
- Verifies MX records and SMTP deliverability.
- Writes `intermediate/enriched_stores.csv`.

Phase 6:

- Reads `intermediate/enriched_stores.csv`.
- Calculates estimated listing hours.
- Splits final leads into volume buckets under `output/`.

## 6. Manual Domain Review

Start the local review UI:

```bash
python3 pipeline/review_server.py
```

Open:

```text
http://localhost:5050
```

Use the UI to:

- Open candidate domains.
- Confirm the correct domain.
- Paste a custom domain.
- Reject a row when no official website exists.

After review:

```bash
python3 pipeline/revalidate_high.py
python3 pipeline/run_pipeline.py --from 5 --to 6
```

## 7. API Keys

Add keys to `.env`.

```bash
APOLLO_SEARCH_KEY=
APOLLO_ENRICH_KEY=
INSTANTLY_KEY=
VIBE_KEY_1=
VIBE_KEY_2=
VIBE_KEY_3=
VIBE_KEY_4=
VIBE_KEY_5=
```

Apollo:

- Log in to Apollo.
- Open the API/developer settings.
- Create or copy an API key.
- Put the search key in `APOLLO_SEARCH_KEY`.
- Put the reveal/enrichment key in `APOLLO_ENRICH_KEY`.
- If your Apollo plan uses one key for both endpoints, use the same value in both variables.

Instantly:

- Log in to Instantly.
- Open API settings.
- Create or copy an API key.
- Put it in `INSTANTLY_KEY`.

Vibe / Explorium:

- Log in to each Vibe/Explorium account.
- Open its API key page.
- Copy the key for each account.
- Paste keys into `VIBE_KEY_1`, `VIBE_KEY_2`, and so on.

## 8. Provider Rotation

The current repo rotates Vibe keys automatically in
`pipeline/phase5_vibe_instantly_enricher.py`.

Run the extended enricher:

```bash
python3 pipeline/phase5_vibe_instantly_enricher.py
```

It rotates through:

```text
VIBE_KEY_1
VIBE_KEY_2
VIBE_KEY_3
VIBE_KEY_4
VIBE_KEY_5
```

The script writes:

```text
intermediate/instantly_vibe_enriched_stores.csv
```

If you want Phase 6 to segment the extended enrichment output, make it the main
Phase 5 output:

```bash
cp intermediate/instantly_vibe_enriched_stores.csv intermediate/enriched_stores.csv
python3 pipeline/phase6_output.py
```

Apollo and Instantly are single-key integrations in this codebase. If a key is
exhausted, replace the key in `.env` and resume from the checkpoint.

Exa, Serper.dev, and Tavily are not called by this GunBroker repo at this
revision. Adding those keys to `.env` will not do anything unless a provider
integration is added first.

## 9. Outputs

Generated files are ignored by Git.

Main intermediate files:

- `sellers_phase1.csv`
- `gunbroker_stores.csv`
- `intermediate/cleaned_stores.csv`
- `intermediate/stores_with_domains.csv`
- `intermediate/enriched_stores.csv`

Final output files:

- `output/low_volume_25-200.csv`
- `output/mid_volume_201-800.csv`
- `output/high_volume_801-2000.csv`
- `output/very_high_volume_2001-3500.csv`
- `output/max_volume_3501-plus.csv`
- `output/flagged_below_threshold.csv`
- `output/needs_manual_review_no_website.csv`

## 10. Validation Commands

Safe validation commands:

```bash
python3 scraper_phase2.py --help
python3 pipeline/run_pipeline.py --help
python3 check_sources.py
python3 -m compileall -q scraper_phase1.py scraper_phase2.py check_sources.py show_results.py pipeline
```

Live validation commands:

```bash
python3 -c "import scraper_phase1 as s; print(s.get_total_pages())"
python3 scraper_phase2.py --test 1
```

The first live command tests whether the seller-store index is reachable. The
second tests Chrome, VPN, and Cloudflare handling.

## 11. Troubleshooting

`HTTP 403` in Phase 1:

- Switch to a US VPN endpoint.
- Try another VPN server.
- Wait if the IP is rate-limited.

Cloudflare loop in Phase 2:

- Use a headed browser.
- Keep the VPN connected to a US server.
- Solve the challenge manually in Chrome.

`sellers_phase1.csv not found`:

- Run `python3 scraper_phase1.py` first.

`gunbroker_stores.csv not found`:

- Run `python3 scraper_phase2.py --resume`.

`intermediate/enriched_stores.csv not found`:

- Run Phases 3-5 first.

Selenium cannot bind a WebDriver port:

- Run outside restricted sandboxes. Selenium needs to start a local WebDriver service.
