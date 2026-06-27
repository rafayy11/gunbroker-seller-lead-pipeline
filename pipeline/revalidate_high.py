#!/usr/bin/env python3
"""
Re-validate existing HIGH-confidence stores with the upgraded scoring rules.
=============================================================================
Applies the strict cap rule that catches:
  • Variation-only matches with no independent source confirmation
    (e.g. squatter ShootStraightinc.com when the real site is shoot-straight.com)
  • SLUG_MATCH-only matches without content match (URL spelling alone)
  • Dead/stale domains that no longer respond

Demotion logic:
  HIGH stays HIGH if:
    score >= 65 AND content-match (FULLNAME_IN_TITLE/BODY) AND
    INDEPENDENT_SOURCE (any source other than `variation`)

What this script does:
  • Reads each HIGH row's `domain_method` column to recover its sources
  • Re-runs score_domain() against the saved website
  • Applies the same cap rule as pick_best (with synthetic INDEPENDENT_SOURCE
    based on the recorded sources)
  • Demotes rows that no longer pass

Resume-safe: rewrites the same CSV, preserving every other column as-is.
Manual edits (e.g. you fixing firearmland.com by hand) are preserved unless
the cap rule fails for them.

Usage:
  python3 pipeline/revalidate_high.py
"""

import csv
import sys
import time
import logging
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from pipeline.config import (
    DOMAINS_CSV, MANUAL_REVIEW_CSV,
    DOMAIN_SCORE_HIGH, DOMAIN_SCORE_MEDIUM,
    HIGH_REQUIRES_ONE_OF,
    MIN_DELAY,
)
from pipeline.phase4_domain_finder import score_domain, _confidence_for

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s │ %(levelname)-5s │ %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("revalidate")


def parse_sources(domain_method: str) -> set[str]:
    """domain_method column is pipe-separated source names: 'variation|ddg'."""
    if not domain_method:
        return set()
    return set(p.strip() for p in domain_method.split('|') if p.strip())


def main():
    log.info("=" * 60)
    log.info("Re-validate ALL rows under corrected cap rule")
    log.info(f"  HIGH threshold:  {DOMAIN_SCORE_HIGH}")
    log.info(f"  HIGH requires:   one of SLUG_MATCH, NAME_EXACT_MATCH,")
    log.info(f"                          FULLNAME_IN_TITLE, FULLNAME_IN_BODY")
    log.info(f"  Note: re-evaluates HIGH and MEDIUM both (so any incorrectly-")
    log.info(f"        demoted rows from earlier runs get re-promoted).")
    log.info("=" * 60)

    if not DOMAINS_CSV.exists():
        log.error(f"Not found: {DOMAINS_CSV}")
        sys.exit(1)

    with open(DOMAINS_CSV, newline='', encoding='utf-8') as f:
        rows = list(csv.DictReader(f))

    # Re-validate any row that has a website populated (HIGH or MEDIUM).
    # LOW/empty rows are left alone (no domain to validate).
    eligible = [r for r in rows if (r.get('website') or '').strip()]
    log.info(f"Loaded {len(rows)} total | {len(eligible)} have a website to re-validate\n")

    promoted = kept = demoted = errors = 0

    for i, row in enumerate(eligible, 1):
        domain  = (row.get('website') or '').strip()
        name    = row.get('store_name', '')
        slug    = row.get('store_slug', '')
        sources = parse_sources(row.get('domain_method', ''))
        old_conf  = row.get('confidence', '')
        old_score = row.get('domain_score', '?')

        try:
            score, reasons, _ = score_domain(domain, name, slug=slug)
        except Exception as e:
            log.warning(f"[{i}/{len(eligible)}] {name} ({domain}): scorer error — {e}")
            errors += 1
            continue

        # Mirror pick_best bookkeeping
        if len(sources) >= 2:
            score += 20
            reasons.append(f'MULTI_SOURCE({len(sources)})')

        # ── Special: BLOCKED domains (Cloudflare/CAPTCHA) ──
        # Don't trash them as LOW — Tier 2 browser pass can solve the challenge.
        # Send to MEDIUM so Phase 4 retries them with browser.
        if 'BLOCKED' in reasons:
            new_conf = 'MEDIUM'
            log.info(f"[{i}/{len(eligible)}] ⏸ {name} → {domain} "
                     f"(BLOCKED, → MEDIUM for Tier 2 browser retry)")
        else:
            new_conf = _confidence_for(score, reasons)

            if new_conf == old_conf:
                kept += 1
                log.info(f"[{i}/{len(eligible)}] = {name} → {domain} ({score}, {new_conf})")
            elif new_conf == 'HIGH':
                promoted += 1
                log.info(f"[{i}/{len(eligible)}] ↑ {name} → {domain} "
                         f"({old_score}→{score}, {old_conf}→HIGH)")
            else:
                demoted += 1
                why = []
                if 'DEAD' in reasons: why.append('dead-site')
                if 'PARKED' in reasons: why.append('parked')
                if 'REDIRECTS_TO_MARKETPLACE' in reasons: why.append('redirects-to-marketplace')
                if not any(r in HIGH_REQUIRES_ONE_OF for r in reasons):
                    why.append('weak-identity-match')
                if not ('FULLNAME_IN_TITLE' in reasons and 'FULLNAME_IN_BODY' in reasons):
                    if not any(r in {'SLUG_MATCH', 'NAME_EXACT_MATCH'} for r in reasons):
                        why.append('content-only-one-match')
                log.warning(f"[{i}/{len(eligible)}] ↓ {name} → {domain} "
                            f"({old_score}→{score}, {old_conf}→{new_conf}) [{','.join(why) or '?'}]")

        # Update row
        row['confidence'] = new_conf
        row['domain_score'] = str(score)
        row['verification_reasons'] = '|'.join(reasons)
        if new_conf == 'LOW':
            row['marketplace_only'] = 'TRUE'
            row['website'] = ''       # truly LOW = clear the bad domain

        time.sleep(MIN_DELAY)

    # Re-write CSV preserving original schema
    fields = list(rows[0].keys()) if rows else []
    with open(DOMAINS_CSV, 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction='ignore')
        w.writeheader()
        w.writerows(rows)
    log.info(f"\nUpdated {DOMAINS_CSV}")

    # Manual review = current MEDIUM rows (now includes the demotions)
    mr_fields = [
        'store_name', 'website', 'confidence', 'domain_score',
        'verification_reasons', 'domain_method', 'all_candidates',
        'seller_id', 'store_url', 'num_items',
    ]
    mr_rows = [r for r in rows if r.get('confidence') == 'MEDIUM']
    with open(MANUAL_REVIEW_CSV, 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=mr_fields, extrasaction='ignore')
        w.writeheader()
        w.writerows(mr_rows)
    log.info(f"Updated {MANUAL_REVIEW_CSV}: {len(mr_rows)} rows for human review")

    log.info("\n" + "=" * 60)
    log.info(f"Re-validated:  {len(eligible)} rows with websites")
    log.info(f"  Unchanged:   {kept}")
    log.info(f"  Promoted:    {promoted}")
    log.info(f"  Demoted:     {demoted}")
    log.info(f"  Errors:      {errors}")
    log.info("=" * 60)


if __name__ == "__main__":
    main()
