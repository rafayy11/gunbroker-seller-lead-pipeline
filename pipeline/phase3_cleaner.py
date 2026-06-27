#!/usr/bin/env python3
"""
Phase 3 — Data Cleaner
======================
Loads gunbroker_stores.csv, normalises store names, resolves true duplicates,
and writes cleaned_stores.csv to the intermediate/ folder.

Duplicate resolution logic:
  - Same cleaned name, same seller ID  → keep one row (highest item count)
  - Same cleaned name, different IDs   → flag as NEEDS_VERIFICATION; both kept
    for Phase 4 browser check
"""

import csv
import re
import sys
import logging
from pathlib import Path
from collections import defaultdict

sys.path.insert(0, str(Path(__file__).parent.parent))
from pipeline.config import INPUT_CSV, CLEANED_CSV, MIN_ITEMS

PHASE1_CSV = INPUT_CSV.parent / "sellers_phase1.csv"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s │ %(levelname)-5s │ %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("phase3")

# ─── Name Normalisation ──────────────────────────────────────────────────────

_STRIP_SUFFIXES_KEY = re.compile(
    r'\s*[\.\-]?\s*(com|net|org|store|shop|guns?|arms?|ammo|firearms?)\s*$',
    re.IGNORECASE,
)
# Display: only strip bare TLD extensions (.com .net .org .co) — keep business words
_STRIP_DOMAIN_TLD = re.compile(
    r'\s*\.\s*(com|net|org|co|io|us|biz)\s*$',
    re.IGNORECASE,
)
_MULTI_SPACE = re.compile(r'\s+')


def normalise_name(raw: str) -> str:
    """Clean a store name for dedup comparison (not for display)."""
    name = raw.strip().strip('"\'')
    name = _STRIP_SUFFIXES_KEY.sub('', name).strip()
    name = _MULTI_SPACE.sub(' ', name)
    return name.lower()


def display_name(raw: str) -> str:
    """Clean a store name for display — only strip trailing TLD (.com etc), keep business words."""
    name = raw.strip().strip('"\'')
    name = _STRIP_DOMAIN_TLD.sub('', name).strip().rstrip('.')
    name = _MULTI_SPACE.sub(' ', name)
    return name


# ─── Item Count Parsing ──────────────────────────────────────────────────────

def parse_items(val: str) -> int:
    """Return integer item count. Approximations (~) and unknowns → -1."""
    if not val or val.strip() in ('', 'UNKNOWN', 'N/A'):
        return -1
    val = val.strip().lstrip('~').replace(',', '')
    try:
        return int(float(val))
    except ValueError:
        return -1


# ─── Seller ID Extraction ────────────────────────────────────────────────────

def extract_seller_id(store_url: str) -> str:
    m = re.search(r'IncludeSellers=(\d+)', store_url or '')
    return m.group(1) if m else ''


# ─── Main ────────────────────────────────────────────────────────────────────

def main():
    log.info("=" * 60)
    log.info("Phase 3 — Data Cleaner")
    log.info("=" * 60)

    if not INPUT_CSV.exists():
        log.error(f"Input not found: {INPUT_CSV}")
        sys.exit(1)

    with open(INPUT_CSV, newline='', encoding='utf-8') as f:
        rows = list(csv.DictReader(f))

    # Join slugs from Phase 1 output (keyed by seller_id)
    slug_map: dict[str, str] = {}
    if PHASE1_CSV.exists():
        with open(PHASE1_CSV, newline='', encoding='utf-8') as f:
            for r in csv.DictReader(f):
                slug_map[r['seller_id']] = r.get('store_slug', '')
        log.info(f"Loaded {len(slug_map)} slugs from sellers_phase1.csv")

    log.info(f"Loaded {len(rows)} rows from {INPUT_CSV.name}")

    # ── Parse & normalise ──
    parsed = []
    for row in rows:
        items = parse_items(row.get('num_items', ''))
        sid   = extract_seller_id(row.get('store_url', ''))
        parsed.append({
            'store_name':    display_name(row.get('store_name', '')),
            'store_name_key': normalise_name(row.get('store_name', '')),
            'store_url':     row.get('store_url', '').strip(),
            'seller_id':     sid,
            'num_items':     items,
            'store_slug':    slug_map.get(sid, row.get('store_slug', '').strip()),
        })

    # ── Group by normalised name ──
    groups: dict[str, list] = defaultdict(list)
    for p in parsed:
        groups[p['store_name_key']].append(p)

    results = []
    dupe_count = 0
    low_vol_count = 0

    for key, group in groups.items():
        if len(group) == 1:
            r = group[0]
            r['duplicate_flag'] = ''
        else:
            # Multiple entries — check if seller IDs differ
            ids = {g['seller_id'] for g in group if g['seller_id']}
            if len(ids) <= 1:
                # Same seller listed twice — keep highest item count
                r = max(group, key=lambda x: x['num_items'])
                r['duplicate_flag'] = ''
            else:
                # Genuinely different sellers with same name — flag all for verification
                for g in group:
                    g['duplicate_flag'] = 'NEEDS_VERIFICATION'
                    results.append(g)
                dupe_count += len(group)
                continue

        results.append(r)

    # ── Apply low-volume flag ──
    for r in results:
        flags = []
        if r['duplicate_flag']:
            flags.append(r['duplicate_flag'])
        if 0 <= r['num_items'] < MIN_ITEMS:
            flags.append('LOW_VOLUME')
            low_vol_count += 1
        elif r['num_items'] == -1:
            flags.append('UNKNOWN_COUNT')
        r['flags'] = '|'.join(flags)

    # ── Write output ──
    fieldnames = [
        'store_name', 'store_name_key', 'seller_id', 'store_url',
        'store_slug', 'num_items', 'flags',
    ]
    with open(CLEANED_CSV, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(results)

    log.info("─" * 60)
    log.info(f"Total stores:      {len(results)}")
    log.info(f"Need verification: {dupe_count}")
    log.info(f"Low volume (<{MIN_ITEMS}):  {low_vol_count}")
    log.info(f"Ready for Phase 4: {len(results) - low_vol_count}")
    log.info(f"Output: {CLEANED_CSV}")
    log.info("=" * 60)


if __name__ == "__main__":
    main()
