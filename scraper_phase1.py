#!/usr/bin/env python3
"""
GunBroker Seller Store Scraper — Phase 1
=========================================
Collects all seller stores from stores.gunbroker.com (WordPress, no Cloudflare).
Uses pure requests as Selenium triggers forceful redirects.
Extracts store name, slug, seller ID, and constructs the search URL.

Output: sellers_phase1.csv
"""

import csv
import re
import sys
import time
import random
import logging
from pathlib import Path

import requests
from bs4 import BeautifulSoup

# ─── Configuration ───────────────────────────────────────────────────────────

BASE_URL = "https://stores.gunbroker.com"
SELLER_LIST_URL = f"{BASE_URL}/seller-stores/"
OUTPUT_FILE = Path(__file__).parent / "sellers_phase1.csv"
PROGRESS_FILE = Path(__file__).parent / "phase1_progress.txt"

# Rate limiting
MIN_DELAY = 1.0  # seconds between requests
MAX_DELAY = 3.0

# Retry config
MAX_RETRIES = 5
RETRY_BACKOFF = 10  # seconds

# ─── Logging ─────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s │ %(levelname)-5s │ %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("phase1")

# ─── HTTP Session ────────────────────────────────────────────────────────────

def get_session():
    s = requests.Session()
    s.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate",
        "Connection": "keep-alive",
    })
    return s

session = get_session()

def fetch(url: str, retries: int = MAX_RETRIES) -> requests.Response:
    """Fetch a URL with retry logic and polite delays."""
    for attempt in range(1, retries + 1):
        try:
            resp = session.get(url, timeout=30, allow_redirects=True)
            resp.raise_for_status()
            
            # Check for the "shell" block page (19KB instead of 140KB+)
            if len(resp.text) < 30000 and "elementor-post" not in resp.text:
                log.warning(f"  Attempt {attempt}/{retries} got stripped page (19KB). You might be rate-limited.")
                if attempt < retries:
                    wait = RETRY_BACKOFF * attempt
                    log.info(f"  Retrying in {wait}s...")
                    time.sleep(wait)
                    continue
                else:
                    raise Exception("Persistently getting stripped shell page. Change your VPN server.")
            
            time.sleep(random.uniform(MIN_DELAY, MAX_DELAY))
            return resp
        except requests.RequestException as e:
            log.warning(f"  Attempt {attempt}/{retries} failed for {url}: {e}")
            if attempt < retries:
                wait = RETRY_BACKOFF * attempt
                log.info(f"  Retrying in {wait}s...")
                time.sleep(wait)
            else:
                raise


# ─── Phase 1a: Scrape seller list pages ─────────────────────────────────────

def get_total_pages() -> int:
    """Detect total pages from the first page's pagination."""
    log.info("Detecting total pages...")
    resp = fetch(SELLER_LIST_URL)
    soup = BeautifulSoup(resp.text, "lxml")

    anchor = soup.find("div", class_="e-load-more-anchor")
    if anchor and anchor.get("data-max-page"):
        total = int(anchor["data-max-page"])
        log.info(f"Found {total} pages via load-more anchor")
        return total

    # Fallback
    matches = re.findall(r'data-max-page="(\d+)"', resp.text)
    if matches:
        total = int(matches[0])
        log.info(f"Found {total} pages via regex")
        return total

    log.warning("Could not detect pagination, defaulting to 1 page")
    return 1


def scrape_seller_list_page(page_num: int) -> list[dict]:
    """Scrape one page of the seller listing, return list of {name, slug}."""
    url = SELLER_LIST_URL if page_num == 1 else f"{SELLER_LIST_URL}{page_num}/"

    log.info(f"Scraping seller list page {page_num}: {url}")
    resp = fetch(url)
    soup = BeautifulSoup(resp.text, "lxml")

    sellers = []
    articles = soup.find_all("article", class_="elementor-post")
    for article in articles:
        title_tag = article.find("h3", class_="elementor-post__title")
        if not title_tag:
            continue
        name = title_tag.get_text(strip=True)

        link_tag = title_tag.find("a")
        if not link_tag or not link_tag.get("href"):
            continue
        href = link_tag["href"]
        
        slug_match = re.search(r"/seller/([^/]+)/?$", href)
        if not slug_match:
            continue
        slug = slug_match.group(1)

        sellers.append({
            "store_name": name,
            "store_slug": slug,
            "redirect_url": href.rstrip("/") + "/",
        })

    log.info(f"  Found {len(sellers)} sellers on page {page_num}")
    return sellers


def scrape_all_sellers() -> list[dict]:
    """Scrape all pages and return complete seller list."""
    total_pages = get_total_pages()
    all_sellers = []

    for page in range(1, total_pages + 1):
        sellers = scrape_seller_list_page(page)
        all_sellers.extend(sellers)
        log.info(f"  Running total: {len(all_sellers)} sellers")

    log.info(f"✓ Collected {len(all_sellers)} sellers from {total_pages} pages")
    return all_sellers


# ─── Phase 1b: Extract SellerID from redirect pages ─────────────────────────

def extract_seller_id(redirect_url: str) -> str | None:
    """Visit a seller redirect page and extract the IncludeSellers ID."""
    try:
        resp = fetch(redirect_url)
        soup = BeautifulSoup(resp.text, "lxml")

        # Method 1
        for a_tag in soup.find_all("a", href=True):
            match = re.search(r"IncludeSellers=(\d+)", a_tag["href"])
            if match:
                return match.group(1)

        # Method 2
        for script in soup.find_all("script"):
            if script.string:
                match = re.search(r"IncludeSellers:\s*(\d+)", script.string)
                if match:
                    return match.group(1)

        log.warning(f"  Could not find SellerID in {redirect_url}")
        return None

    except Exception as e:
        log.error(f"  Failed to fetch {redirect_url}: {e}")
        return None


# ─── Progress Tracking ──────────────────────────────────────────────────────

def load_progress() -> set:
    """Load set of already-processed slugs."""
    if PROGRESS_FILE.exists():
        return set(PROGRESS_FILE.read_text().strip().split("\n"))
    return set()


def save_progress(slug: str):
    """Append a processed slug to progress file."""
    with open(PROGRESS_FILE, "a") as f:
        f.write(slug + "\n")


# ─── Main ────────────────────────────────────────────────────────────────────

def main():
    log.info("=" * 60)
    log.info("GunBroker Seller Store Scraper — Phase 1 (Requests)")
    log.info("=" * 60)

    log.info("\n── Step 1: Scraping seller listing pages ──")
    all_sellers = scrape_all_sellers()

    if not all_sellers:
        log.error("No sellers found! Exiting.")
        sys.exit(1)

    log.info(f"\n── Step 2: Extracting SellerIDs from {len(all_sellers)} redirect pages ──")
    processed = load_progress()
    results = []

    if OUTPUT_FILE.exists() and processed:
        with open(OUTPUT_FILE, "r", newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            results = list(reader)
        log.info(f"Resuming: {len(results)} sellers already processed")

    for i, seller in enumerate(all_sellers, 1):
        slug = seller["store_slug"]

        if slug in processed:
            continue

        log.info(f"[{i}/{len(all_sellers)}] {seller['store_name']} ({slug})")
        seller_id = extract_seller_id(seller["redirect_url"])

        if seller_id:
            store_url = f"https://www.gunbroker.com/All/search?IncludeSellers={seller_id}"
            result = {
                "store_name": seller["store_name"],
                "store_slug": slug,
                "seller_id": seller_id,
                "store_url": store_url,
            }
            results.append(result)
            log.info(f"  ✓ SellerID={seller_id}")
        else:
            result = {
                "store_name": seller["store_name"],
                "store_slug": slug,
                "seller_id": "NOT_FOUND",
                "store_url": "",
            }
            results.append(result)
            log.warning(f"  ✗ SellerID not found")

        save_progress(slug)

        with open(OUTPUT_FILE, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=["store_name", "store_slug", "seller_id", "store_url"])
            writer.writeheader()
            writer.writerows(results)

    log.info("\n" + "=" * 60)
    found = sum(1 for r in results if r["seller_id"] != "NOT_FOUND")
    missing = len(results) - found
    log.info(f"✓ Phase 1 complete!")
    log.info(f"  Total sellers: {len(results)}")
    log.info(f"  With SellerID: {found}")
    log.info(f"  Missing ID:    {missing}")
    log.info(f"  Output: {OUTPUT_FILE}")

    if PROGRESS_FILE.exists():
        PROGRESS_FILE.unlink()

    log.info("=" * 60)


if __name__ == "__main__":
    main()
