# Instantly + Vibe Email Enrichment - Implementation Summary

## What Was Implemented

### 1. **Instantly Integration** (`_instantly_find_emails`)
- Uses Instantly.ai API for email discovery
- Endpoint: `https://api.apollo.io/v1/email-finder`
- Bearer token authentication via `INSTANTLY_KEY`
- Returns list of emails found for a domain
- Inserted as **Tier 1b** (after Apollo, before web scraping)

### 2. **Vibe Prospecting Integration** (`_vibe_find_person`)
- B2B prospecting via Explorium/Vibe API
- Endpoint: `https://api.vibeprosecting.com/v1/search`
- Round-robin key rotation through 5 available keys
- Searches for decision-makers: owner, CEO, founder, manager
- Returns name, email, and title
- Inserted as **Tier 1c** (after Instantly, before web scraping)

### 3. **Round-Robin Key Rotation**
- `_get_next_vibe_key()` rotates through VIBE_KEY_1...5
- Thread-safe via `_VIBE_LOCK`
- Spreads requests evenly across available keys

## Enrichment Pipeline (New Order)

```
Tier 1a: Apollo       → decision-maker name + email reveal
Tier 1b: Instantly    → domain email finder (NEW)
Tier 1c: Vibe         → B2B prospecting search (NEW)
Tier 2:  Web Scrape   → requests + SeleniumBase fallback
Tier 3:  DuckDuckGo   → public email search
Tier 4:  Generic SMTP → verified fallback prefixes
```

## Output File
- **New CSV**: `instantly_vibe_enriched_stores.csv`
- **New Checkpoint**: `phase5_vibe_instantly_checkpoint.json`
- **Separate run**: Does NOT overwrite existing enriched_stores.csv

## Status
- **Run started**: 2026-05-06 22:41:10
- **Current progress**: Processing store 5/292
- **Note**: SMTP verification is time-intensive (~2-3 minutes per batch of generic prefixes)

## Expected Completion
- Estimated runtime: 30-45 minutes (12-worker thread pool)
- Will write CSV incrementally (every 10 stores + final)

---

**File**: instantly_vibe_enriched_stores.csv will be ready once enrichment completes.
