#!/usr/bin/env python3
"""
GunBroker Seller Store Scraper — Phase 2
=========================================
Uses SeleniumBase UC Mode to visit Cloudflare-protected search pages
and extract item counts for each seller.

Prerequisites:
  - sellers_phase1.csv from Phase 1
  - Proton VPN connected (system-wide, US server)
  - Chrome browser installed

Usage:
  python scraper_phase2.py              # Start from beginning
  python scraper_phase2.py --resume     # Resume from last checkpoint
  python scraper_phase2.py --test 5     # Test with first N sellers only

Output: gunbroker_stores.csv
"""

import csv
import json
import sys
import time
import random
import logging
import argparse
import re
from pathlib import Path

from seleniumbase import SB

# ─── Configuration ───────────────────────────────────────────────────────────

INPUT_FILE = Path(__file__).parent / "sellers_phase1.csv"
OUTPUT_FILE = Path(__file__).parent / "gunbroker_stores.csv"
CHECKPOINT_FILE = Path(__file__).parent / "phase2_checkpoint.json"

# Rate limiting
MIN_DELAY = 3.0
MAX_DELAY = 8.0

# Timeouts
PAGE_WAIT = 8          # seconds to wait after page load for Angular to render
CLOUDFLARE_TIMEOUT = 120  # max seconds for manual CF solving

# ─── Logging ─────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s │ %(levelname)-5s │ %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("phase2")

# ─── Checkpoint Management ──────────────────────────────────────────────────

def load_checkpoint() -> dict:
    if CHECKPOINT_FILE.exists():
        with open(CHECKPOINT_FILE, "r") as f:
            return json.load(f)
    return {"completed": {}}


def save_checkpoint(checkpoint: dict):
    with open(CHECKPOINT_FILE, "w") as f:
        json.dump(checkpoint, f, indent=2)


# ─── Cloudflare Detection ───────────────────────────────────────────────────

def is_cloudflare_challenge(sb) -> bool:
    """Detect if Cloudflare challenge page is showing."""
    try:
        src = sb.get_page_source()
        indicators = [
            "challenges.cloudflare.com",
            "cf-browser-verification",
            "Checking your browser",
            "Just a moment...",
            "Verify you are human",
            "cf-turnstile",
        ]
        return any(ind.lower() in src.lower() for ind in indicators)
    except Exception:
        return False


def wait_for_cloudflare(sb, timeout: int = CLOUDFLARE_TIMEOUT) -> bool:
    """Handle Cloudflare challenge — auto-click then manual fallback."""
    log.warning("  ⚠ Cloudflare challenge detected!")

    # Try auto-click first
    try:
        sb.uc_gui_click_captcha()
        time.sleep(3)
        if not is_cloudflare_challenge(sb):
            log.info("  ✓ Auto-solved!")
            return True
    except Exception:
        pass

    log.warning(f"  → Solve CAPTCHA manually in the browser (timeout: {timeout}s)")
    start = time.time()
    while time.time() - start < timeout:
        if not is_cloudflare_challenge(sb):
            log.info("  ✓ Challenge resolved!")
            return True
        time.sleep(2)

    log.error("  ✗ Challenge timeout!")
    return False


# ─── Item Count Extraction ──────────────────────────────────────────────────

def extract_item_count(sb) -> str:
    """
    Extract the item count from a GunBroker search results page.

    The page uses AngularJS with three .num-of-items divs:
    1. ng-show="resultsLoaded && count <= 10000" — Angular-populated (visible after load)
    2. ng-show="resultsLoaded && count > 10000"  — Angular-populated (visible for large counts)
    3. ng-hide="resultsLoaded"                    — Server-side rendered fallback (visible before Angular)

    The third div contains the SSR count like "960 Items Found" and is visible
    before Angular kicks in. After Angular loads, divs 1 or 2 become visible instead.
    """
    page_source = sb.get_page_source()

    # ── Method 1: Extract from the visible .num-of-items div ──
    # After Angular loads, the ng-show divs get the count via ng-bind.
    # Try to get the text from visible num-of-items elements.
    try:
        # Try each num-of-items div
        elements = sb.find_elements("css selector", "div.num-of-items")
        for elem in elements:
            if elem.is_displayed():
                text = elem.text.strip()
                if text:
                    # Extract the number from "960 Items Found" or "Narrow your search. Over 10,040 Items Found"
                    match = re.search(r'(\d[\d,]*)\s+Items?\s+Found', text, re.IGNORECASE)
                    if match:
                        return match.group(1).replace(",", "")
    except Exception:
        pass

    # ── Method 2: Parse all .num-of-items from raw HTML ──
    # Catches the SSR fallback div: <div class="num-of-items" ng-hide="resultsLoaded">960 Items Found</div>
    matches = re.findall(
        r'<div\s+class="num-of-items[^"]*"[^>]*>([^<]*Items?\s+Found[^<]*)</div>',
        page_source, re.IGNORECASE
    )
    for text in matches:
        text = text.strip()
        num_match = re.search(r'(\d[\d,]*)', text)
        if num_match:
            return num_match.group(1).replace(",", "")

    # ── Method 3: Look for AngularJS scope data in page source ──
    # Sometimes the count is in JSON-like data in the page
    count_patterns = [
        r'"countReturned"\s*:\s*(\d+)',
        r'"count"\s*:\s*(\d+)',
        r'"totalItems"\s*:\s*(\d+)',
        r'"totalResults"\s*:\s*(\d+)',
    ]
    for pattern in count_patterns:
        match = re.search(pattern, page_source)
        if match:
            return match.group(1)

    # ── Method 4: Check pagination for total pages × page size ──
    # data-page-count attribute on nav element
    nav_match = re.search(r'data-page-count="(\d+)"', page_source)
    if nav_match:
        total_pages = int(nav_match.group(1))
        # Default page size is 24
        pagesize_match = re.search(r'pagesize[=:](\d+)', page_source, re.IGNORECASE)
        page_size = int(pagesize_match.group(1)) if pagesize_match else 24
        estimated_count = total_pages * page_size
        return f"~{estimated_count}"

    # ── Method 5: Check if "no results" ──
    no_result_patterns = [
        r'no\s+items?\s+found',
        r'0\s+Items?\s+Found',
        r'no\s+results',
        r'did not match any items',
    ]
    for pattern in no_result_patterns:
        if re.search(pattern, page_source, re.IGNORECASE):
            return "0"

    return "UNKNOWN"


# ─── Main ────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="GunBroker Phase 2 Scraper")
    parser.add_argument("--resume", action="store_true", help="Resume from last checkpoint")
    parser.add_argument("--test", type=int, default=0, help="Test mode: only process N sellers")
    args = parser.parse_args()

    if not INPUT_FILE.exists():
        log.error(f"Input file not found: {INPUT_FILE}")
        log.error("Run scraper_phase1.py first!")
        sys.exit(1)

    # Load seller data
    with open(INPUT_FILE, "r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        sellers = [row for row in reader if row.get("seller_id") != "NOT_FOUND"]

    log.info(f"Loaded {len(sellers)} sellers from Phase 1")

    if args.test:
        sellers = sellers[:args.test]
        log.info(f"Test mode: processing only {args.test} sellers")

    # Load checkpoint
    checkpoint = load_checkpoint() if args.resume else {"completed": {}}
    results = []

    if args.resume and OUTPUT_FILE.exists():
        with open(OUTPUT_FILE, "r", newline="", encoding="utf-8") as f:
            results = list(csv.DictReader(f))
        log.info(f"Resuming: {len(results)} already done")

    log.info("=" * 60)
    log.info("GunBroker Seller Store Scraper — Phase 2")
    log.info("Make sure Proton VPN is connected to a US server!")
    log.info("=" * 60)

    with SB(uc=True, headed=True, chromium_arg="--disable-gpu") as sb:
        # Warm up — visit homepage first
        log.info("Warming up browser...")
        sb.uc_open_with_reconnect("https://www.gunbroker.com", 5)
        time.sleep(3)

        if is_cloudflare_challenge(sb):
            if not wait_for_cloudflare(sb):
                log.error("Cannot bypass initial Cloudflare. Check VPN and retry.")
                sys.exit(1)

        log.info("Browser ready. Starting scrape...\n")

        failed_consecutive = 0

        for i, seller in enumerate(sellers):
            seller_id = seller["seller_id"]
            store_name = seller["store_name"]
            store_url = seller["store_url"]

            # Skip completed
            if seller_id in checkpoint["completed"]:
                continue

            log.info(f"[{i+1}/{len(sellers)}] {store_name}")
            log.info(f"  URL: {store_url}")

            try:
                # Navigate
                sb.uc_open_with_reconnect(store_url, 4)
                time.sleep(2)

                # Cloudflare check
                if is_cloudflare_challenge(sb):
                    if not wait_for_cloudflare(sb):
                        log.error(f"  ✗ Skipping {store_name}")
                        failed_consecutive += 1
                        if failed_consecutive >= 3:
                            log.error("3 consecutive CF failures — pausing 60s...")
                            time.sleep(60)
                            failed_consecutive = 0
                        continue

                failed_consecutive = 0

                # Wait for AngularJS to render the page
                time.sleep(PAGE_WAIT)

                # Extract item count
                item_count = extract_item_count(sb)
                log.info(f"  ✓ Items: {item_count}")

                result = {
                    "store_name": store_name,
                    "store_url": store_url,
                    "num_items": item_count,
                }
                results.append(result)

                # Save checkpoint
                checkpoint["completed"][seller_id] = item_count
                save_checkpoint(checkpoint)

                # Save CSV (crash-safe)
                with open(OUTPUT_FILE, "w", newline="", encoding="utf-8") as f:
                    writer = csv.DictWriter(f, fieldnames=["store_name", "store_url", "num_items"])
                    writer.writeheader()
                    writer.writerows(results)

            except Exception as e:
                log.error(f"  ✗ Error: {e}")
                save_checkpoint(checkpoint)
                failed_consecutive += 1

            # Polite delay
            delay = random.uniform(MIN_DELAY, MAX_DELAY)
            log.info(f"  Waiting {delay:.1f}s...")
            time.sleep(delay)

    # Summary
    log.info("\n" + "=" * 60)
    log.info(f"✓ Phase 2 complete!")
    log.info(f"  Processed: {len(results)} sellers")
    known = sum(1 for r in results if r["num_items"] not in ("UNKNOWN", ""))
    log.info(f"  With item count: {known}")
    log.info(f"  Unknown:         {len(results) - known}")
    log.info(f"  Output: {OUTPUT_FILE}")
    log.info("=" * 60)


if __name__ == "__main__":
    main()
