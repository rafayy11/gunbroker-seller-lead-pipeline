#!/usr/bin/env python3
"""
Phase 6 — Output Builder (v2: cleaner schema, fewer flags)
===========================================================
Reads enriched_stores.csv and produces the five volume-segmented CSVs.

Schema (final output columns):
  store_name | website | num_items | listing_hours |
  email | email_confidence | email_type | all_emails |
  flags | domain_confidence | verification_reasons |
  seller_id | store_url

listing_hours = round(num_items × 9 / 60)  (ROUND_HALF_UP — .5+ rounds up)

Flagging rules (intentionally minimal):
  LOW_VOLUME        → stores with num_items < 25 (separated out)
  MARKETPLACE_ONLY  → no external domain found

NOT flagged (per spec): NO_EMAIL — we never disqualify a store for missing an
email if it has a valid website; the waterfall in Phase 5 was already exhausted.
The email column simply remains empty in those rare cases.

Outputs:
  output/low_volume.csv         — 25–200 items
  output/mid_volume.csv         — 201–800 items
  output/high_volume.csv        — 801–2000 items
  output/very_high_volume.csv   — 2001–3500 items
  output/max_volume.csv         — 3501–10000 items
  output/flagged_below_threshold.csv  — < 25 items (separated)
"""

import csv
import sys
import logging
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from pipeline.config import (
    ENRICHED_CSV, OUTPUT_DIR, VOLUME_SEGMENTS, MIN_ITEMS,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s │ %(levelname)-5s │ %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("phase6")

FLAGGED_CSV = OUTPUT_DIR / "flagged_below_threshold.csv"

OUTPUT_FIELDS = [
    'store_name',
    'website',
    'num_items',
    'listing_hours',
    'email',
    'email_confidence',
    'email_type',
    'all_emails',
    'flags',
    'domain_confidence',
    'verification_reasons',
    'seller_id',
    'store_url',
]


# ─── Listing Hours ───────────────────────────────────────────────────────────

def calc_listing_hours(num_items: int) -> int:
    """round(num_items × 9 / 60) — .5 always rounds UP (not banker's)."""
    if num_items <= 0:
        return 0
    raw = Decimal(str(num_items * 9)) / Decimal('60')
    return int(raw.quantize(Decimal('1'), rounding=ROUND_HALF_UP))


# ─── Flag Builder ────────────────────────────────────────────────────────────

def build_flags(row: dict, items: int) -> str:
    """Per spec: only LOW_VOLUME and MARKETPLACE_ONLY get flagged."""
    flags = []
    if items < MIN_ITEMS and items >= 0:
        flags.append('LOW_VOLUME')
    if (row.get('marketplace_only') or '').upper() == 'TRUE':
        flags.append('MARKETPLACE_ONLY')
    if not row.get('website'):
        # Defensive: domain finder may have missed this case
        if 'MARKETPLACE_ONLY' not in flags:
            flags.append('MARKETPLACE_ONLY')
    return '|'.join(flags)


# ─── Volume Segment Lookup ───────────────────────────────────────────────────

def get_segment(num_items: int) -> str | None:
    for name, lo, hi in VOLUME_SEGMENTS:
        if lo <= num_items <= hi:
            return name
    if num_items > 10000:
        return 'max_volume'
    return None


# ─── Main ────────────────────────────────────────────────────────────────────

def main():
    log.info("=" * 60)
    log.info("Phase 6 — Output Builder")
    log.info("=" * 60)

    if not ENRICHED_CSV.exists():
        log.error(f"Run Phase 5 first: {ENRICHED_CSV} not found")
        sys.exit(1)

    with open(ENRICHED_CSV, newline='', encoding='utf-8') as f:
        rows = list(csv.DictReader(f))
    log.info(f"Loaded {len(rows)} enriched stores")

    buckets: dict[str, list] = {seg[0]: [] for seg in VOLUME_SEGMENTS}
    flagged: list[dict] = []
    skipped: list[dict] = []
    needs_review: list[dict] = []

    for row in rows:
        try:
            items = int(row.get('num_items', -1) or -1)
        except (ValueError, TypeError):
            items = -1

        flags_str = build_flags(row, items)

        out = {
            'store_name':           row.get('store_name', ''),
            'website':              row.get('website', ''),
            'num_items':            items if items >= 0 else '',
            'listing_hours':        calc_listing_hours(items) if items >= 0 else '',
            'email':                row.get('email', ''),
            'email_confidence':     row.get('email_confidence', ''),
            'email_type':           row.get('email_type', ''),
            'all_emails':           row.get('all_emails', ''),
            'flags':                flags_str,
            'domain_confidence':    row.get('confidence', ''),
            'verification_reasons': row.get('verification_reasons', ''),
            'seller_id':            row.get('seller_id', ''),
            'store_url':            row.get('store_url', ''),
        }

        if items < 0:
            skipped.append(out)
            continue

        if items < MIN_ITEMS:
            flagged.append(out)
            continue
            
        if 'MARKETPLACE_ONLY' in flags_str:
            needs_review.append(out)
            continue

        seg = get_segment(items)
        if seg:
            buckets[seg].append(out)
        else:
            skipped.append(out)

    # ── Write segmented CSVs ──
    total_written = 0
    for seg_name, lo, hi in VOLUME_SEGMENTS:
        records = buckets[seg_name]
        
        # If it's max volume, it goes up to infinity, so we can denote it as 'plus'
        if seg_name == 'max_volume':
            filename = f"{seg_name}_{lo}-plus.csv"
        else:
            filename = f"{seg_name}_{lo}-{hi}.csv"
            
        path = OUTPUT_DIR / filename
        with open(path, 'w', newline='', encoding='utf-8') as f:
            w = csv.DictWriter(f, fieldnames=OUTPUT_FIELDS)
            w.writeheader()
            w.writerows(records)
        log.info(f"  {seg_name:20s} ({lo:>5}–{hi:<5}): {len(records):>3} stores → {path.name}")
        total_written += len(records)

    # ── Write flagged file (below threshold) ──
    if flagged:
        with open(FLAGGED_CSV, 'w', newline='', encoding='utf-8') as f:
            w = csv.DictWriter(f, fieldnames=OUTPUT_FIELDS)
            w.writeheader()
            w.writerows(flagged)
        log.info(f"  {'flagged_below_threshold':20s} (< {MIN_ITEMS}):    {len(flagged):>3} stores → {FLAGGED_CSV.name}")

    # ── Write Needs Manual Review file (no website) ──
    if needs_review:
        review_path = OUTPUT_DIR / "needs_manual_review_no_website.csv"
        with open(review_path, 'w', newline='', encoding='utf-8') as f:
            w = csv.DictWriter(f, fieldnames=OUTPUT_FIELDS)
            w.writeheader()
            w.writerows(needs_review)
        log.info(f"  {'needs_manual_review':20s} (no website): {len(needs_review):>3} stores → {review_path.name}")

    # ── Summary ──
    log.info("\n" + "─" * 60)
    log.info(f"Total input:         {len(rows)}")
    log.info(f"Written to volumes:  {total_written}")
    log.info(f"Needs Manual Review: {len(needs_review)}")
    log.info(f"Below threshold:     {len(flagged)}")
    log.info(f"Skipped (unknown):   {len(skipped)}")

    log.info("\nEmail coverage per segment (HIGH/MED/LOW/none):")
    for seg_name, _, _ in VOLUME_SEGMENTS:
        recs = buckets[seg_name]
        h = sum(1 for r in recs if r.get('email_confidence') == 'HIGH')
        m = sum(1 for r in recs if r.get('email_confidence') == 'MEDIUM')
        l = sum(1 for r in recs if r.get('email_confidence') == 'LOW')
        n = sum(1 for r in recs if not r.get('email'))
        log.info(f"  {seg_name:20s}: H={h:>3} M={m:>3} L={l:>3} none={n:>3}  / total {len(recs)}")

    mp_only = sum(
        1 for seg in buckets.values() for r in seg
        if 'MARKETPLACE_ONLY' in r.get('flags', '')
    )
    log.info(f"\nMarketplace-only (no website): {mp_only}")
    log.info(f"\nOutput directory: {OUTPUT_DIR}")
    log.info("=" * 60)


if __name__ == "__main__":
    main()
