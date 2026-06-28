#!/usr/bin/env python3
import csv
import json
from pathlib import Path

ENRICHED = Path('intermediate/enriched_stores.csv')

# Check for Apollo API key
try:
    from pipeline.config import APOLLO_SEARCH_KEY, APOLLO_ENRICH_KEY
    print(f"APOLLO_SEARCH_KEY present: {bool(APOLLO_SEARCH_KEY)}")
    print(f"APOLLO_ENRICH_KEY present:  {bool(APOLLO_ENRICH_KEY)}")
except Exception:
    print("Could not load Apollo keys from config")

if not ENRICHED.exists():
    print(f"\nNo generated enrichment file found at {ENRICHED}.")
    print("Run pipeline/phase5_enricher.py before checking email sources.")
    raise SystemExit(0)

rows = list(csv.DictReader(open(ENRICHED, newline='', encoding='utf-8')))

# Check email sources from CSV
enriched = [r for r in rows if r['email_type'] == 'enriched']
print(f"\n=== ENRICHED EMAIL SOURCES ({len(enriched)} total) ===")
for r in enriched[:8]:
    all_e = r.get('all_emails', '')
    print(f"{r['store_name'][:30]:30} | {r['email']}")

# Check checkpoint
checkpoint_file = Path('intermediate/phase5_checkpoint.json')
if checkpoint_file.exists():
    data = json.loads(checkpoint_file.read_text())
    print(f"\n=== CHECKPOINT ===")
    print(f"Total stored: {len(data)}")
    # Look for actual Apollo usage
    sample = list(data.values())[:2]
    for item in sample:
        if isinstance(item, dict):
            print(f"Sample keys: {list(item.keys())}")
