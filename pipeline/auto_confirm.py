#!/usr/bin/env python3
"""
Auto-Confirm — 6-signal strict verification.
=============================================
For every row in stores_with_domains.csv that has a website but is not yet
USER_CONFIRMED, re-fetch the page and check 6 hard signals. ALL must pass:

  1. SEARCH_SOURCE   — domain came from a real search engine (Bing/DDG/YP/GB
                       profile/listing), not just a `variation` guess
  2. SLUG_MATCH      — bare domain == store slug (exact, no fuzzy)
                       OR NAME_EXACT_MATCH (suffix-stripped name == bare)
  3. NAME_IN_TITLE   — page <title> contains the store name (substring)
  4. NAME_IN_BODY    — page body contains the store name
  5. GUN_CONTEXT     — page has 2+ gun-store keywords (firearms / FFL / etc.)
  6. CLEAN_PAGE      — not blocked, not parked, not redirect to marketplace,
                       not dead (HTTP error)

If all 6 pass → row is stamped HIGH + USER_CONFIRMED + AUTO_6_SIGNAL.
If any signal fails → row is left untouched (stays MEDIUM for manual review).

Why this is safe: requiring exact slug match + name in TITLE + name in BODY
together rules out coincidental matches, parked pages with the name on a
sale banner, and squatter sites that just spell the slug.

Re-fetches each domain. ~10–15 minutes for ~250 rows.

Usage:  python3 pipeline/auto_confirm.py
"""

import csv
import sys
import time
import logging
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from pipeline.config import DOMAINS_CSV, MIN_DELAY
from pipeline.phase4_domain_finder import score_domain

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s │ %(levelname)-5s │ %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("auto-confirm")

# Sources that count as "search engine confirmed" — anything that performed
# real lookup against an external system.  Pure `variation` is just a guess
# we generated programmatically, so it does NOT count.
SEARCH_SOURCES = {
    'ddg', 'bing', 'browser_search', 'browser_ddg',
    'gb_profile', 'gb_listing', 'yellowpages', 'stores_page',
}


def evaluate_row(row: dict) -> tuple[bool, list[str], str]:
    """
    Returns (passed, fresh_reasons, fail_reason).
    `fresh_reasons` is the score_domain output (with USER_CONFIRMED appended on pass).
    """
    domain = (row.get('website') or '').strip()
    if not domain:
        return False, [], 'no_domain'

    name = row.get('store_name', '')
    slug = row.get('store_slug', '')
    sources = {s for s in (row.get('domain_method') or '').split('|') if s}

    # ── Signal 1: at least one real search source ─────────────────────────
    if not (sources & SEARCH_SOURCES):
        return False, [], 'fail_1_variation_only'

    # Re-fetch and re-score
    try:
        score, reasons, _ = score_domain(domain, name, slug=slug)
    except Exception as e:
        return False, [], f'fetch_error:{type(e).__name__}'

    # ── Signal 6: clean page (not blocked / dead / parked / redirect) ─────
    if score == -1 or 'BLOCKED' in reasons:
        return False, reasons, 'fail_6_blocked'
    if 'DEAD' in reasons:
        return False, reasons, 'fail_6_dead'
    if 'PARKED' in reasons:
        return False, reasons, 'fail_6_parked'
    if 'REDIRECTS_TO_MARKETPLACE' in reasons:
        return False, reasons, 'fail_6_redirect_marketplace'
    if 'THIN_CONTENT' in reasons:
        return False, reasons, 'fail_6_thin_content'

    # ── Signal 2: exact SLUG_MATCH or NAME_EXACT_MATCH (no fuzzy) ─────────
    if not ('SLUG_MATCH' in reasons or 'NAME_EXACT_MATCH' in reasons):
        return False, reasons, 'fail_2_no_url_match'

    # ── Signal 3: store name in <title> ───────────────────────────────────
    if 'FULLNAME_IN_TITLE' not in reasons:
        return False, reasons, 'fail_3_no_name_in_title'

    # ── Signal 4: store name in body ──────────────────────────────────────
    if 'FULLNAME_IN_BODY' not in reasons:
        return False, reasons, 'fail_4_no_name_in_body'

    # ── Signal 5: 2+ gun-store keywords ───────────────────────────────────
    if not any(r.startswith('GUN_CONTEXT(') for r in reasons):
        return False, reasons, 'fail_5_no_gun_context'

    # All 6 passed
    reasons.extend(['USER_CONFIRMED', 'AUTO_6_SIGNAL'])
    return True, reasons, ''


def main():
    if not DOMAINS_CSV.exists():
        log.error(f"Not found: {DOMAINS_CSV}")
        sys.exit(1)

    with open(DOMAINS_CSV, newline='', encoding='utf-8') as f:
        rows = list(csv.DictReader(f))
    log.info(f"Loaded {len(rows)} rows from {DOMAINS_CSV.name}")

    # Auto-confirm targets only NEWLY discovered candidates that the user
    # hasn't manually populated yet. Per spec, any row whose `website`
    # column was already populated (manually verified by you or in a
    # previous run) is left untouched — we trust your manual work.
    #
    # Logic:
    #   - Skip rows where the website was set by hand (no USER_CONFIRMED yet
    #     means user populated it but didn't stamp; we still respect their value)
    #   - Skip rows already stamped USER_CONFIRMED
    #   - Process anything else with a website
    eligible = [
        r for r in rows
        if (r.get('website') or '').strip()
        and 'USER_CONFIRMED' not in (r.get('verification_reasons') or '')
        and 'AUTO_6_SIGNAL' not in (r.get('verification_reasons') or '')
        # Treat manually-populated rows as off-limits: only auto-confirm rows
        # where Phase 4 added a verification_reasons trail (i.e. NOT empty).
        # If reasons is empty, the user populated the website by hand.
        and (r.get('verification_reasons') or '').strip()
    ]
    skipped_manual = sum(
        1 for r in rows
        if (r.get('website') or '').strip()
        and not (r.get('verification_reasons') or '').strip()
    )
    log.info(f"Eligible for auto-confirm:    {len(eligible)}")
    log.info(f"Skipped (manually populated): {skipped_manual}\n")

    confirmed = 0
    failed = 0
    fail_counts: dict[str, int] = {}

    for i, row in enumerate(eligible, 1):
        name = row.get('store_name', '')
        domain = row.get('website', '')

        passed, fresh_reasons, fail_reason = evaluate_row(row)
        if passed:
            row['confidence'] = 'HIGH'
            row['verification_reasons'] = '|'.join(fresh_reasons)
            confirmed += 1
            log.info(f"[{i:>4}/{len(eligible)}] ✓ {name[:40]:<40}  →  {domain}")
        else:
            failed += 1
            fail_counts[fail_reason] = fail_counts.get(fail_reason, 0) + 1
            log.info(f"[{i:>4}/{len(eligible)}] ✗ {name[:40]:<40}  →  {domain}  [{fail_reason}]")

        time.sleep(MIN_DELAY)

    # Re-write CSV
    if rows:
        with open(DOMAINS_CSV, 'w', newline='', encoding='utf-8') as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()), extrasaction='ignore')
            w.writeheader()
            w.writerows(rows)

    log.info("\n" + "=" * 60)
    log.info(f"Auto-confirmed:    {confirmed}")
    log.info(f"Need manual review: {failed}")
    log.info("\nFailure breakdown:")
    for reason in sorted(fail_counts, key=fail_counts.get, reverse=True):
        log.info(f"  {reason:<32}  {fail_counts[reason]}")
    log.info("=" * 60)
    log.info(f"\nNext step: python3 pipeline/review_server.py")


if __name__ == "__main__":
    main()
