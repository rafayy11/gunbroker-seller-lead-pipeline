#!/usr/bin/env python3
"""
Phase 4 — Domain Finder (v2: multi-source + verified)
======================================================
Discovers and verifies the official website for each store using multiple
independent sources. Each candidate domain is scored by visiting its
homepage and matching content against the store name + gun-store context.

Discovery sources (run in two tiers — free → browser):

  TIER 1 (no browser, fast, free):
    A) stores.gunbroker.com/seller/{slug}/  — external page links
    B) DuckDuckGo search                    — "{name} gun store"
    C) Bing search                          — fallback search engine
    D) Domain-name variations               — {slug}.com, {name}guns.com, etc.
    E) Yellow Pages local listing           — business directory

  TIER 2 (SeleniumBase, only if Tier 1 fails to find HIGH confidence):
    F) GunBroker user profile page
    G) GunBroker active listing description (sellers often link their own site here)

Verification scoring (per candidate):
    +30  HTTP 200, real content
    +25  Page TITLE contains store name
    +25  Page BODY contains store name
    +15  Gun-store keywords present
    +5   SSL working
    +20  Found by ≥2 independent sources
   -100  Parked / for-sale domain
   -100  Redirects to a marketplace

Confidence levels:
    HIGH    >= 55   → auto-accepted, written to stores_with_domains.csv
    MEDIUM  30-54   → flagged, written to needs_manual_review.csv
    LOW     < 30    → rejected → MARKETPLACE_ONLY

Output:
    intermediate/stores_with_domains.csv  (all stores with verdict)
    output/needs_manual_review.csv        (MEDIUM-confidence subset for human eyes)
"""

import csv
import difflib
import json
import re
import subprocess
import sys
import time
import random
import logging
from pathlib import Path
from urllib.parse import urlparse, quote
from collections import Counter

import requests
from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).parent.parent))
from pipeline.config import (
    CLEANED_CSV, DOMAINS_CSV, MANUAL_REVIEW_CSV,
    MARKETPLACE_DOMAINS, MIN_DELAY, MAX_DELAY,
    DOMAIN_SCORE_HIGH, DOMAIN_SCORE_MEDIUM,
    GUN_CONTEXT_KEYWORDS, PARKED_DOMAIN_SIGNALS,
    HIGH_REQUIRES_ONE_OF, MIN_TOKENS_FOR_BONUS,
    CAPTCHA_WAIT_PRIORITY, CAPTCHA_WAIT_NORMAL,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s │ %(levelname)-5s │ %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("phase4")

CHECKPOINT = DOMAINS_CSV.parent / "phase4_checkpoint.json"
STORES_BASE = "https://stores.gunbroker.com"
GB_PROFILE  = "https://www.gunbroker.com/User/UserProfile?userID={}"
GB_SEARCH   = "https://www.gunbroker.com/All/search?IncludeSellers={}"

# ─── HTTP Session ────────────────────────────────────────────────────────────

def get_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    })
    return s

SESSION = get_session()


def safe_get(url: str, timeout: int = 12) -> requests.Response | None:
    try:
        r = SESSION.get(url, timeout=timeout, allow_redirects=True)
        return r if r.status_code < 500 else None
    except Exception:
        return None


# ─── Domain Helpers ──────────────────────────────────────────────────────────

def clean_search_name(name: str) -> str:
    """Strip trailing numbers and common legal suffixes for better search results."""
    # Remove LLC, Inc, Co, etc.
    name = re.sub(r'\b(llc|inc|co|corp|limited|ltd|gunbroker|guns|firearms)\b', '', name, flags=re.I)
    # Remove trailing numbers
    name = re.sub(r'\d+$', '', name.strip())
    # Remove extra spaces
    return ' '.join(name.split())


def extract_domain(url: str) -> str:
    if not url:
        return ''
    if not url.startswith(('http://', 'https://')):
        url = 'https://' + url
    try:
        netloc = urlparse(url).netloc.lower()
        return netloc[4:] if netloc.startswith('www.') else netloc
    except Exception:
        return ''


def is_marketplace(domain: str) -> bool:
    if not domain:
        return False
    d = domain.lower().lstrip('www.')
    return any(d == m or d.endswith('.' + m) for m in MARKETPLACE_DOMAINS)


def is_valid_domain(d: str) -> bool:
    return (
        bool(d)
        and '.' in d
        and len(d) > 4
        and not re.search(r'\.(png|jpg|gif|css|js|svg|webp|ico)$', d)
        and not d.endswith('.gov')
    )


_CAMEL_RE = re.compile(r'(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])')

# Generic gun-industry words — they appear on every competitor's site, so they
# can't identify a specific store. Used to filter "distinctive" tokens.
_GENERIC_WORDS = {
    'gun', 'guns', 'arms', 'ammo', 'ammunition', 'firearm', 'firearms',
    'rifle', 'rifles', 'pistol', 'pistols', 'shop', 'store', 'shooting',
    'tactical', 'sport', 'sports', 'sporting', 'outdoor', 'outdoors',
    'and', 'the', 'inc', 'llc', 'co', 'company', 'corp', 'enterprise',
    'enterprises', 'group', 'usa', 'america',
}


def name_tokens(store_name: str) -> list[str]:
    """
    Distinctive word tokens from store name (excludes generic gun-industry words).
    Splits CamelCase: 'BlackMarketArms' → ['black', 'market'] (arms dropped — generic)
    """
    spaced = _CAMEL_RE.sub(' ', store_name)
    cleaned = re.sub(r'[^a-zA-Z0-9 ]', ' ', spaced.lower())
    return [t for t in cleaned.split() if len(t) > 2 and t not in _GENERIC_WORDS]


_COMPANY_SUFFIXES = (
    'incorporated', 'corporation', 'limited', 'company',
    'inc', 'llc', 'corp', 'ltd', 'co',
)

def strip_company_suffix(s: str) -> str:
    """
    Remove trailing 'Inc / LLC / Co / Corp / etc.' from a name.
    Handles both space-separated ('Acme Inc') and merged ('AcmeInc').
    """
    if not s:
        return s
    # 1) With separator (comma/period/space/dash)
    s = re.sub(
        r'\s*[,.\-]?\s*\b(inc|llc|co|company|corp|corporation|ltd|limited|incorporated)\.?\s*$',
        '', s, flags=re.IGNORECASE,
    ).strip()
    # 2) Attached suffix (no separator), only if base remains substantial
    lower = s.lower()
    for suffix in _COMPANY_SUFFIXES:
        if lower.endswith(suffix) and len(s) > len(suffix) + 4:
            s = s[:-len(suffix)]
            break
    return s.rstrip('.,- ')


def name_flat(store_name: str) -> str:
    """All-lowercase letters/digits only, with company suffix stripped — for slug-style equality."""
    cleaned = strip_company_suffix(store_name)
    return re.sub(r'[^a-z0-9]', '', cleaned.lower())


_NAME_HAS_GUN_WORD_RE = re.compile(
    r'\b(gun|guns|firearm|firearms|arms|ammo|ammunition|rifle|rifles|'
    r'pistol|pistols|shotgun|tactical|gunshop|gunstore|armory|armoury)\b',
    re.IGNORECASE,
)
# Same regex but without word boundaries (catches CamelCase like 'TheGunDock')
_NAME_HAS_GUN_SUBSTRING_RE = re.compile(
    r'(gun|firearm|arms?|ammo|ammunition|rifle|pistol|shotgun|armory|armoury)',
    re.IGNORECASE,
)


def _name_already_gun_related(store_name: str) -> bool:
    """True if the store name itself contains a gun/firearm-related word."""
    spaced = _CAMEL_RE.sub(' ', store_name)
    return bool(_NAME_HAS_GUN_WORD_RE.search(spaced)) or bool(
        _NAME_HAS_GUN_SUBSTRING_RE.search(re.sub(r'[^a-zA-Z]', '', store_name))
    )


def search_query_variants(store_name: str) -> list[str]:
    """
    Search engines are tried in this priority order (the engine stops as
    soon as it finds enough candidate domains):

      Names WITHOUT a gun-related word (e.g. 'ApocalypseSports', 'Cool F/X'):
        1. {cleaned} firearms                  ← primary, minimal noise
        2. "{cleaned}"                         ← quoted, no keyword
        3. {cleaned} firearm gun store         ← verbose fallback if 1+2 missed
        4. "{original}"                        ← last-resort exact

      Names WITH a gun-related word (e.g. 'TheGunDock', 'BlackMarketArms'):
        1. {cleaned}                           ← keyword already in name
        2. "{cleaned}"
        3. "{original}"
    """
    cleaned = clean_search_name(store_name)
    spaced  = _CAMEL_RE.sub(' ', store_name).strip()
    needs_kw = not _name_already_gun_related(store_name)

    variants: list[str] = []
    if cleaned and len(cleaned) >= 4:
        if needs_kw:
            variants.append(f'{cleaned} firearms')              # 1. minimal kw
            variants.append(f'"{cleaned}"')                     # 2. quoted, no kw
            variants.append(f'{cleaned} firearm gun store')     # 3. verbose fallback
        else:
            variants.append(cleaned)                            # 1. as-is
            variants.append(f'"{cleaned}"')                     # 2. quoted

    if spaced and spaced.lower() != cleaned.lower():
        variants.append(f'{spaced} firearms' if needs_kw else spaced)

    variants.append(f'"{store_name}"')                          # last-resort exact
    return list(dict.fromkeys(v for v in variants if v))


def text_flat(text: str) -> str:
    """Squash all whitespace from text — so 'Black Market Arms' matches 'blackmarketarms'."""
    return re.sub(r'\s+', '', text.lower())


# ─── Priority Candidate Detection ────────────────────────────────────────────

def is_priority_candidate(domain: str, store_name: str, slug: str) -> bool:
    """
    A candidate is 'priority' (most-likely-official) when its bare-letter form
    matches the GunBroker slug OR the flattened store name. These deserve
    extended CAPTCHA waits and forced browser verification on 403s.
    """
    if not domain:
        return False
    bare = re.sub(r'\.(com|net|org|us|co|io|biz|shop)$', '', domain.lower())
    bare = re.sub(r'[^a-z0-9]', '', bare)
    if not bare or len(bare) < 5:
        return False

    if slug:
        slug_clean = re.sub(r'-(com|net|org|llc|inc)$', '', slug.lower())
        slug_flat  = re.sub(r'[^a-z0-9]', '', slug_clean)
        if bare == slug_flat:
            return True

    name_compact = name_flat(store_name)
    return bare == name_compact and len(name_compact) >= 5


_BLOCKED_HTTP_CODES = {403, 429, 503}
_BLOCKED_HTML_SIGNALS = (
    'cloudflare', 'cf-browser-verification', 'cf-turnstile',
    'just a moment', 'verify you are human', 'checking your browser',
    'attention required', 'access denied', 'enable javascript and cookies',
)


def _looks_blocked(resp: requests.Response | None) -> bool:
    if not resp:
        return False
    if resp.status_code in _BLOCKED_HTTP_CODES:
        return True
    try:
        snippet = resp.text[:5000].lower()
    except Exception:
        return False
    return any(sig in snippet for sig in _BLOCKED_HTML_SIGNALS)


# ─── Verification Scorer ─────────────────────────────────────────────────────

def score_domain(domain: str, store_name: str, slug: str = '') -> tuple[int, list[str], str]:
    """
    Visit the candidate domain and score how confidently it belongs to this store.
    Returns (score, reasons, final_url).
    """
    if not is_valid_domain(domain):
        return 0, ['INVALID_DOMAIN'], ''

    score = 0
    reasons: list[str] = []

    # ── Slug match: if the domain's bare name equals the GunBroker slug, very strong signal ──
    bare = re.sub(r'\.(com|net|org|us|co|io|biz|shop)$', '', domain.lower())
    bare = re.sub(r'[^a-z0-9]', '', bare)
    if slug:
        slug_clean = re.sub(r'-(com|net|org|llc|inc)$', '', slug.lower())
        slug_flat  = re.sub(r'[^a-z0-9]', '', slug_clean)
        if bare == slug_flat and len(slug_flat) >= 5:
            score += 30
            reasons.append('SLUG_MATCH')

    # Also boost when bare domain equals the flattened store name
    name_compact = name_flat(store_name)
    if bare == name_compact and len(name_compact) >= 5 and 'SLUG_MATCH' not in reasons:
        score += 30
        reasons.append('NAME_EXACT_MATCH')

    # Try HTTPS first, then HTTP
    resp = None
    for scheme in ('https://www.', 'https://', 'http://www.', 'http://'):
        try:
            resp = SESSION.get(scheme + domain, timeout=10, allow_redirects=True)
            if resp.status_code < 500:
                break
        except Exception:
            continue

    if _looks_blocked(resp):
        if any(r in {'SLUG_MATCH', 'NAME_EXACT_MATCH'} for r in reasons):
            score += 35
            reasons.append('LIVE_INFERRED')
            reasons.append('BLOCKED_BUT_NAME_MATCH')
            if resp and str(resp.url).startswith('https'):
                score += 5
                reasons.append('SSL')
            return score, reasons, (resp.url if resp else '')
        return -1, ['BLOCKED'], (resp.url if resp else '')

    if not resp or resp.status_code >= 400:
        return 0, ['DEAD'], ''

    final_domain = extract_domain(resp.url)
    if is_marketplace(final_domain):
        return -100, ['REDIRECTS_TO_MARKETPLACE'], resp.url

    html = resp.text
    html_lower = html.lower()

    # Parked-domain check
    if any(sig in html_lower[:3000] for sig in PARKED_DOMAIN_SIGNALS):
        return -100, ['PARKED'], resp.url

    # Live + real content
    if len(html) > 1500:
        score += 30
        reasons.append('LIVE')
    else:
        return 0, ['THIN_CONTENT'], resp.url

    if resp.url.startswith('https'):
        score += 5
        reasons.append('SSL')

    soup = BeautifulSoup(html, 'lxml')
    title = (soup.title.string if soup.title and soup.title.string else '').lower()
    body  = soup.get_text(separator=' ', strip=True).lower()[:10000]

    title_flat = text_flat(title)
    body_flat  = text_flat(body)

    # ── Strongest name signal: the FULL compact name appears as a substring ──
    if len(name_compact) >= 5:
        if name_compact in title_flat:
            score += 30
            reasons.append('FULLNAME_IN_TITLE')
        if name_compact in body_flat:
            score += 25
            reasons.append('FULLNAME_IN_BODY')

    # ── Weaker signal: ALL distinctive tokens co-occur (not just one) ──
    tokens = name_tokens(store_name)
    if tokens:
        title_hits = sum(1 for t in tokens if t in title or t in title_flat)
        body_hits  = sum(1 for t in tokens if t in body or t in body_flat)
        
        if len(tokens) == len(set(tokens)) and len(tokens) >= 1:
            if title_hits == len(tokens):
                score += 15
                reasons.append(f'ALL_TOKENS_IN_TITLE({len(tokens)})')
            if body_hits == len(tokens):
                score += 10
                reasons.append(f'ALL_TOKENS_IN_BODY({len(tokens)})')

        significant = [t for t in tokens if len(t) > 3]
        if len(significant) >= 2 and body_hits < 2:
            score -= 50
            reasons.append('STRICT_TOKEN_FAIL')

    storefront_keywords = ['cart', 'checkout', 'my account', 'shop now', 'products', 'shipping policy', 'ffl']
    storefront_hits = sum(1 for kw in storefront_keywords if kw in body)
    if storefront_hits >= 1:
        score += 20
        reasons.append(f'STOREFRONT_INDICATORS({storefront_hits})')
    else:
        score -= 40
        reasons.append('NOT_A_STOREFRONT')

    kw_hits = sum(1 for kw in GUN_CONTEXT_KEYWORDS if kw in body)
    if kw_hits >= 2:
        score += 10
        reasons.append(f'GUN_CONTEXT({kw_hits})')

    return score, reasons, resp.url


# ─── Tier 1 Discovery: free, no browser ──────────────────────────────────────

def from_stores_page(slug: str) -> list[str]:
    """Source A — stores.gunbroker.com/seller/{slug}/ external links."""
    if not slug:
        return []
    resp = safe_get(f"{STORES_BASE}/seller/{slug}/")
    if not resp:
        return []
    soup = BeautifulSoup(resp.text, 'lxml')
    domains = []
    for a in soup.find_all('a', href=True):
        href = a['href']
        if not href.startswith('http'):
            continue
        d = extract_domain(href)
        if (d and not is_marketplace(d) and is_valid_domain(d)
                and 'stores.gunbroker' not in d):
            domains.append(d)
    return list(dict.fromkeys(domains))[:5]


def from_ddg(name: str) -> list[str]:
    """Source B — DuckDuckGo search."""
    domains: list[str] = []
    try:
        from duckduckgo_search import DDGS
    except ImportError:
        return []

    q = f"{clean_search_name(name)} guns -site:gunbroker.com -site:armslist.com"
    try:
        with DDGS() as ddgs:
            for r in ddgs.text(q, max_results=8):
                d = extract_domain(r.get('href', ''))
                if d and not is_marketplace(d) and is_valid_domain(d):
                    domains.append(d)
    except Exception:
        pass
    return list(dict.fromkeys(domains))[:5]


def from_bing(name: str) -> list[str]:
    """Source C — Bing HTML scrape."""
    domains: list[str] = []
    q = quote(f"{clean_search_name(name)} firearms")
    resp = safe_get(f"https://www.bing.com/search?q={q}", timeout=15)
    if not resp:
        return []
    soup = BeautifulSoup(resp.text, 'lxml')
    for tag in soup.select('li.b_algo h2 a'):
        href = tag.get('href')
        if not href or 'bing.com' in href: continue
        d = extract_domain(href)
        if d and not is_marketplace(d) and is_valid_domain(d):
            domains.append(d)
    return list(dict.fromkeys(domains))[:5]


def from_variations(name: str, slug: str) -> list[str]:
    """Source D — common domain naming patterns (Deprioritized)."""
    bases = set()

    if slug:
        clean_slug = re.sub(r'-(com|net|org|llc|inc|co|corp|limited)$', '', slug.lower())
        clean_slug = re.sub(r'\d+$', '', clean_slug)
        bases.add(clean_slug)
        bases.add(clean_slug.replace('-', ''))

    flat = re.sub(r'[^a-z0-9]', '', name.lower())
    flat_no_num = re.sub(r'\d+$', '', flat)
    if flat and len(flat) >= 4:
        bases.add(flat)
    if flat_no_num and len(flat_no_num) >= 4:
        bases.add(flat_no_num)

    candidates = []
    for base in bases:
        if 3 <= len(base) <= 30:
            for tld in ('.com', '.net', '.us'):
                candidates.append(base + tld)
            for suffix in ('guns', 'firearms', 'store', 'shop'):
                candidates.append(base + suffix + '.com')

    return list(dict.fromkeys(candidates))[:12]


def from_yellowpages(name: str) -> list[str]:
    """Source E — Yellow Pages local listing."""
    cleaned = clean_search_name(name)
    q = quote(f"{cleaned} guns")
    resp = safe_get(f"https://www.yellowpages.com/search?search_terms={q}", timeout=15)
    if not resp:
        return []
    soup = BeautifulSoup(resp.text, 'lxml')
    domains = []
    for a in soup.find_all('a', href=True):
        cls = ' '.join(a.get('class', []))
        if 'track-visit-website' in cls or 'website' in cls.lower():
            href = a['href']
            d = extract_domain(href)
            if d and not is_marketplace(d) and is_valid_domain(d) and 'yellowpages.com' not in d:
                domains.append(d)
    return list(dict.fromkeys(domains))[:5]


# ─── Tier 2 Discovery: SeleniumBase (Cloudflare) ─────────────────────────────

def from_gb_profile(sb, seller_id: str) -> list[str]:
    """Source F — GunBroker user profile page."""
    if not seller_id:
        return []
    try:
        sb.uc_open_with_reconnect(GB_PROFILE.format(seller_id), 4)
        time.sleep(4)
        soup = BeautifulSoup(sb.get_page_source(), 'lxml')
        domains = []
        for a in soup.find_all('a', href=True):
            href = a['href']
            if href.startswith('http'):
                d = extract_domain(href)
                if d and not is_marketplace(d) and is_valid_domain(d) and 'gunbroker' not in d:
                    domains.append(d)
        return list(dict.fromkeys(domains))[:5]
    except Exception as e:
        log.debug(f"  GB profile err: {e}")
        return []


def is_cloudflare_blocking(sb) -> bool:
    """Strict CF challenge detection."""
    try:
        src = sb.get_page_source()
        if not src or len(src) > 100_000:
            return False
        src_lower = src.lower()
        strict_sigs = ('class="cf-error-code"', '<form id="challenge-form"', 'id="cf-please-wait"')
        if any(sig in src_lower for sig in strict_sigs):
            return True
        return False
    except Exception:
        return False


def wait_for_human_if_blocked(sb, max_wait: int | None = None, priority: bool = False) -> bool:
    """If Cloudflare/CAPTCHA is detected, wait for human solver."""
    if not is_cloudflare_blocking(sb):
        return True
    if max_wait is None:
        max_wait = CAPTCHA_WAIT_PRIORITY if priority else CAPTCHA_WAIT_NORMAL
    log.warning(f"  ⚠ CAPTCHA detected — Waiting up to {max_wait}s.")
    try:
        sb.uc_gui_click_captcha()
    except Exception:
        pass
    deadline = time.time() + max_wait
    while time.time() < deadline:
        if not is_cloudflare_blocking(sb):
            return True
        time.sleep(3)
    return False


def score_domain_browser(sb, domain: str, store_name: str, slug: str = '',
                         priority: bool | None = None) -> tuple[int, list[str], str]:
    """Browser-based scoring."""
    if priority is None:
        priority = is_priority_candidate(domain, store_name, slug)
    if not is_valid_domain(domain):
        return 0, ['INVALID_DOMAIN'], ''

    score = 0
    reasons: list[str] = []

    try:
        sb.uc_open_with_reconnect(f"https://www.{domain}", 4)
        time.sleep(3)
    except Exception:
        return 0, ['DEAD'], ''

    if is_cloudflare_blocking(sb):
        if not wait_for_human_if_blocked(sb, priority=priority):
            return -1, ['STILL_BLOCKED'], ''

    try:
        final_url = sb.get_current_url()
        html = sb.get_page_source()
        
        # Simple confirmation
        log.info(f"  [USER REVIEW] Site: {final_url}")
        user_choice = input("  Is this the store? [y/n/s]: ").lower().strip()
        
        if user_choice == 'y':
            score += 200; reasons.append('USER_CONFIRMED')
            domain = extract_domain(final_url)
        elif user_choice == 'n':
            return -100, ['USER_REJECTED'], final_url
        elif user_choice == 's':
            return 0, ['USER_SKIPPED'], final_url
    except Exception:
        return 0, ['DEAD'], ''

    if len(html) < 1500: return 0, ['THIN_CONTENT'], final_url
    score += 30; reasons.append('LIVE')
    
    return score, reasons, final_url


def from_browser_search(sb, store_name: str) -> list[str]:
    """
    Source H — Interactive Search Mode.
    The script searches Bing/DDG and then STOPS to let YOU find the site.
    """
    cleaned = clean_search_name(store_name)
    q = f"{cleaned} official website guns"
    bing_url = f"https://www.bing.com/search?q={quote(q)}"
    
    log.info(f"\n{'='*60}")
    log.info(f"  [SEARCHING] {store_name}")
    log.info(f"{'='*60}")
    
    try:
        sb.uc_open_with_reconnect(bing_url, 4)
        log.info(f"  [ACTION] I have opened Bing search for you.")
        log.info(f"  [?] Please find and CLICK the correct official website.")
        log.info(f"  [?] Once you are on the store page, type 'y' in the terminal.")
        log.info(f"  [?] If you cannot find a website, type 'n' to skip.")
        
        # Flush stdin to prevent "ghost" inputs from previous stores
        try:
            import termios
            termios.tcflush(sys.stdin, termios.TCIFLUSH)
        except Exception:
            pass

        while True:
            user_choice = input("\n  Found it? [y=Confirm / n=None / s=Skip]: ").lower().strip()
            
            if user_choice == 'y':
                # Switch to the last tab opened (in case the site opened in a new window)
                handles = sb.driver.window_handles
                if len(handles) > 1:
                    sb.driver.switch_to.window(handles[-1])
                
                final_url = sb.get_current_url()
                if 'bing.com' in final_url or 'duckduckgo.com' in final_url:
                    log.warning("  [!] You are still on the search page! Navigate to the store first.")
                    # Switch back to the search tab if they were wrong
                    sb.driver.switch_to.window(handles[0])
                    continue
                
                d = extract_domain(final_url)
                if d:
                    log.info(f"  [SUCCESS] Captured: {d}")
                    return [d]
                else:
                    log.warning("  [!] Could not extract domain from this URL. Try another page?")
                    continue

            elif user_choice == 'n':
                log.info(f"  [NONE] Marking as no-website found.")
                return ["__NONE__"]

            elif user_choice == 's':
                log.info(f"  [SKIP] Skipping store for later.")
                # We return an empty list which triggers the technical fallback
                # or just moves on if we handle it in main.
                return ["__SKIP__"]
            
            else:
                print("  [!] Invalid choice. Please type 'y', 'n', or 's'.")
            
    except Exception as e:
        if "no such window" in str(e).lower() or "target window already closed" in str(e).lower():
            log.error("  [!] Browser window was closed! I will try to re-open it for the next store.")
            return ["__RESTART_BROWSER__"]
        log.error(f"  [ERROR] Browser search failed: {e}")
        return []
        
    return []


# Keep the old name as an alias for backwards compatibility
from_browser_ddg = from_browser_search


def pick_best_browser(
    sb,
    candidates_with_sources: list[tuple[str, str]],
    store_name: str,
    slug: str = '',
    max_verify: int = 5,
) -> dict:
    """
    Tier 2 browser picker. Sorts priority candidates first and verifies them
    via SeleniumBase (so the human can solve any CAPTCHA without us moving on).
    Per spec: priority candidates get 7-min CAPTCHA wait, non-priority 90s.
    """
    if not candidates_with_sources:
        return {'domain': '', 'score': 0, 'confidence': 'LOW',
                'reasons': ['NO_CANDIDATES'], 'sources': '', 'all_scored': []}

    source_map: dict[str, list[str]] = {}
    for d, src in candidates_with_sources:
        source_map.setdefault(d, []).append(src)

    # Priority-first, then most-confirmed
    def rank(domain: str) -> tuple:
        prio = is_priority_candidate(domain, store_name, slug)
        n    = len(set(source_map[domain]))
        return (-int(prio), -n)

    ordered = sorted(source_map.keys(), key=rank)[:max_verify]

    scored = []
    for domain in ordered:
        srcs = source_map[domain]
        unique_srcs = set(srcs)
        prio = is_priority_candidate(domain, store_name, slug)
        score, reasons, _ = score_domain_browser(sb, domain, store_name, slug=slug, priority=prio)

        # Skip STILL_BLOCKED — never score stale CAPTCHA HTML
        if score == -1 and 'STILL_BLOCKED' in reasons:
            scored.append({'domain': domain, 'score': -1, 'reasons': reasons,
                           'sources': '|'.join(unique_srcs)})
            continue

        if len(unique_srcs) >= 2:
            score += 20
            reasons.append(f'MULTI_SOURCE({len(unique_srcs)})')

        # Browser-tier source counts as independent (it's a real fetch we did)
        independent = (unique_srcs - {'variation'}) | {'browser_verified'}
        reasons.append(f'INDEPENDENT_SOURCE({len(independent)})')

        scored.append({'domain': domain, 'score': score, 'reasons': reasons,
                       'sources': '|'.join(unique_srcs)})

        # Early exit on a confident HIGH (saves human's time on remaining candidates)
        if _confidence_for(score, reasons) == 'HIGH':
            break

    scored.sort(key=lambda x: x['score'], reverse=True)
    best = scored[0]
    confidence = _confidence_for(best['score'], best['reasons'])

    return {
        'domain': best['domain'] if confidence != 'LOW' else '',
        'score': best['score'],
        'confidence': confidence,
        'reasons': best['reasons'],
        'sources': best['sources'],
        'all_scored': scored,
    }


def from_active_listing(sb, seller_id: str) -> list[str]:
    """
    Source G — Visit one of the seller's active GunBroker listings and scan
    the description for any external URLs (sellers often advertise their site).
    """
    if not seller_id:
        return []
    try:
        sb.uc_open_with_reconnect(GB_SEARCH.format(seller_id), 4)
        time.sleep(5)
        soup = BeautifulSoup(sb.get_page_source(), 'lxml')

        # Find first item link
        item_url = None
        for a in soup.find_all('a', href=True):
            href = a['href']
            if '/Item/' in href:
                item_url = href if href.startswith('http') else f'https://www.gunbroker.com{href}'
                break

        if not item_url:
            return []

        sb.uc_open_with_reconnect(item_url, 4)
        time.sleep(4)
        listing_html = sb.get_page_source()

        # Pull every URL from the page; descriptions rarely use href tags reliably
        url_pattern = re.compile(r'https?://[a-zA-Z0-9\.\-_/]+')
        domains: list[str] = []
        for m in url_pattern.finditer(listing_html):
            d = extract_domain(m.group(0))
            if (d and not is_marketplace(d) and is_valid_domain(d)
                    and 'gunbroker' not in d
                    and not any(blocked in d for blocked in (
                        'cloudflare', 'doubleclick', 'google', 'facebook',
                        'fontawesome', 'jquery', 'crazyegg', 'listrak',
                        'quantserve', 'gstatic', 'cloudfront', 'cdnjs',
                    ))):
                domains.append(d)
        return list(dict.fromkeys(domains))[:8]
    except Exception as e:
        log.debug(f"  Listing scrape err: {e}")
        return []


# ─── Pick best candidate ─────────────────────────────────────────────────────

def _confidence_for(score: int, reasons: list[str]) -> str:
    """
    Note on BLOCKED: handled UPSTREAM in the revalidator/pipeline
    """
    if score < DOMAIN_SCORE_MEDIUM:
        return 'LOW'
    
    # A store is only HIGH if YOU confirmed it in the browser
    if 'USER_CONFIRMED' in reasons:
        return 'HIGH'
        
    return 'MEDIUM'


def pick_best(
    candidates_with_sources: list[tuple[str, str]],
    store_name: str,
    slug: str = '',
) -> dict:
    """
    Tier 1 picker. Score every unique candidate via requests, sort priority-first,
    apply cap rule, return best.

    Special return field 'blocked_priority' lists priority candidates that came
    back as BLOCKED — Tier 2 must re-test these in the browser before deciding.
    """
    if not candidates_with_sources:
        return {'domain': '', 'score': 0, 'confidence': 'LOW',
                'reasons': ['NO_CANDIDATES'], 'sources': '', 'all_scored': [],
                'blocked_priority': []}

    # Tally sources per domain
    source_map: dict[str, list[str]] = {}
    for d, src in candidates_with_sources:
        source_map.setdefault(d, []).append(src)

    # Fix 4: priority-first ordering — score slug/name-exact matches first
    def priority_rank(domain: str) -> tuple:
        is_priority = is_priority_candidate(domain, store_name, slug)
        n_sources   = len(set(source_map[domain]))
        return (-int(is_priority), -n_sources)   # priority, then most-confirmed

    ordered_domains = sorted(source_map.keys(), key=priority_rank)

    scored: list[dict] = []
    blocked_priority: list[dict] = []   # Fix 1: priority candidates blocked by CF

    for domain in ordered_domains:
        srcs = source_map[domain]
        score, reasons, _ = score_domain(domain, store_name, slug=slug)
        unique_srcs = set(srcs)
        n_unique = len(unique_srcs)
        if n_unique >= 2:
            score += 20
            reasons.append(f'MULTI_SOURCE({n_unique})')

        # NEW: track INDEPENDENT_SOURCE — anything other than `variation`.
        # Variation is just a guess; without an external confirmation we
        # cannot trust the candidate enough for HIGH (cap rule in _confidence_for).
        independent = unique_srcs - {'variation'}
        if independent:
            reasons.append(f'INDEPENDENT_SOURCE({len(independent)})')

        entry = {
            'domain':   domain,
            'score':    score,
            'reasons':  reasons,
            'sources':  '|'.join(unique_srcs),
            'priority': is_priority_candidate(domain, store_name, slug),
        }

        # Track blocked priority candidates separately (sentinel score = -1)
        if score == -1 and 'BLOCKED' in reasons and entry['priority']:
            blocked_priority.append(entry)
        else:
            scored.append(entry)

    scored.sort(key=lambda x: x['score'], reverse=True)

    if not scored:
        # All candidates were blocked-priority; nothing scored yet
        return {'domain': '', 'score': 0, 'confidence': 'LOW',
                'reasons': ['ALL_BLOCKED'], 'sources': '', 'all_scored': [],
                'blocked_priority': blocked_priority}

    best = scored[0]
    confidence = _confidence_for(best['score'], best['reasons'])

    return {
        'domain':   best['domain'] if confidence != 'LOW' else '',
        'score':    best['score'],
        'confidence': confidence,
        'reasons':  best['reasons'],
        'sources':  best['sources'],
        'all_scored': scored[:5],
        'blocked_priority': blocked_priority,
    }


# ─── VPN Auto-Toggle (macOS) ─────────────────────────────────────────────────

def verify_us_ip() -> tuple[bool, str]:
    """Hit a free IP-info API to confirm public IP is US-based."""
    for url in ('https://ipapi.co/json/', 'https://ipinfo.io/json'):
        try:
            r = requests.get(url, timeout=10)
            if r.ok:
                data = r.json()
                country = (data.get('country_code') or data.get('country') or '').upper()
                ip      = data.get('ip', '?')
                return country == 'US', f"{ip} ({country})"
        except Exception:
            continue
    return False, 'unknown'


def auto_activate_vpn(app_name: str = 'SetupVPN', wait_seconds: int = 45) -> bool:
    """
    Launch SetupVPN macOS app and verify US IP within `wait_seconds`.
    Relies on SetupVPN's "auto-connect on launch" behaviour.
    Returns True if a US IP is confirmed, False otherwise.
    """
    log.info(f"  Launching {app_name} via `open -a`...")
    try:
        subprocess.run(['open', '-a', app_name], check=False, timeout=10)
    except Exception as e:
        log.warning(f"  Failed to launch {app_name}: {e}")
        return False

    deadline = time.time() + wait_seconds
    last_status = ''
    while time.time() < deadline:
        ok, status = verify_us_ip()
        if status != last_status:
            log.info(f"  IP check: {status}")
            last_status = status
        if ok:
            return True
        time.sleep(5)

    log.warning(f"  Timeout: still not on US IP after {wait_seconds}s")
    return False


# ─── Checkpoint I/O ──────────────────────────────────────────────────────────

def load_checkpoint() -> dict:
    if CHECKPOINT.exists():
        with open(CHECKPOINT) as f:
            return json.load(f)
    return {}

def save_checkpoint(cp: dict):
    with open(CHECKPOINT, 'w') as f:
        json.dump(cp, f)


def write_csv(results: list[dict]):
    """Write ONLY HIGH-confidence rows to the master CSV."""
    high_only = [r for r in results if r.get('confidence') == 'HIGH']
    if not high_only:
        return

    fieldnames = [
        'store_name', 'store_name_key', 'seller_id', 'store_url',
        'store_slug', 'num_items', 'flags',
        'website', 'confidence', 'domain_score', 'domain_method',
        'verification_reasons', 'all_candidates', 'marketplace_only',
    ]
    with open(DOMAINS_CSV, 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction='ignore')
        w.writeheader()
        w.writerows(high_only)


# ─── Main ────────────────────────────────────────────────────────────────────

def main():
    import argparse
    parser = argparse.ArgumentParser(description="Phase 4 — Domain Finder")
    parser.add_argument(
        '--tier1-only', action='store_true',
        help='Skip Tier 2 browser pass — let auto_confirm + review_server '
             'handle verification instead. Much faster.',
    )
    args = parser.parse_args()

    log.info("=" * 60)
    log.info("Phase 4 — Domain Finder (multi-source verified)")
    if args.tier1_only:
        log.info("MODE: Tier 1 only (browser pass skipped)")
    log.info("=" * 60)

    if not CLEANED_CSV.exists():
        log.error(f"Run Phase 3 first: {CLEANED_CSV} not found")
        sys.exit(1)

    with open(CLEANED_CSV, newline='', encoding='utf-8') as f:
        stores = list(csv.DictReader(f))

    # Skip LOW_VOLUME stores entirely — they aren't worth the request budget
    active = [s for s in stores if 'LOW_VOLUME' not in s.get('flags', '')]
    log.info(f"Loaded {len(stores)} total / {len(active)} active (≥25 items)")

    checkpoint = load_checkpoint()
    results = []  # High confidence records
    review_rows = [] # Low/Medium confidence records for manual_review.csv

    if DOMAINS_CSV.exists():
        with open(DOMAINS_CSV, newline='', encoding='utf-8') as f:
            results = list(csv.DictReader(f))
        log.info(f"Resuming Master: {len(results)} HIGH stores found.")

    # Skip HIGH-confidence rows from master list
    done_high_ids = {r['seller_id'] for r in results if r.get('confidence') == 'HIGH'}
    
    # ALSO skip stores already in the manual review list (they are 'done' too)
    done_review_ids = set()
    if MANUAL_REVIEW_CSV.exists():
        try:
            with open(MANUAL_REVIEW_CSV, newline='', encoding='utf-8') as f:
                review_rows = list(csv.DictReader(f))
                done_review_ids = {r['seller_id'] for r in review_rows}
        except Exception:
            pass
    log.info(f"Resuming Review List: {len(done_review_ids)} stores already categorized as Low/Medium.")

    pending = [s for s in active if s['seller_id'] not in done_high_ids and s['seller_id'] not in done_review_ids]
    log.info(f"To process: {len(pending)} stores.")

    # The 'results' list used for final saving must ONLY contain HIGH confidence
    results = [r for r in results if r.get('confidence') == 'HIGH']

    # Drop empty-website rows from results so they can be rewritten with new candidates.
    # Anything with a populated website stays exactly as-is.
    results = [r for r in results if (r.get('website') or '').strip()]

    # ─── Combined Discovery Loop ─────────────────────────────────────────────

    SB = None
    if not args.tier1_only:
        try:
            from seleniumbase import SB
        except ImportError:
            log.error("SeleniumBase not installed — Tier 2 will be skipped.")

    use_browser = (SB is not None) and not args.tier1_only

    # Open SB once for the whole run, only if we'll actually use it
    if use_browser:
        sb_ctx = SB(uc=True, headed=True, chromium_arg="--disable-gpu")
    else:
        import contextlib
        sb_ctx = contextlib.nullcontext(None)

    with sb_ctx as sb:
        if use_browser and sb is not None:
            log.info("Opening Unified Browser Session for Tier 2...")

        for i, store in enumerate(pending, 1):
            sid  = store['seller_id']
            name = store['store_name']
            slug = store.get('store_slug', '')

            log.info(f"[{i}/{len(pending)}] Processing: {name} (id:{sid})")

            # --- TIER 1: FAST SEARCH (free engines + variation + YP) ---
            candidates = []
            per_source: dict[str, int] = {}
            for src_fn, src_name in [
                (lambda: from_stores_page(slug),    'stores_page'),
                (lambda: from_ddg(name),            'ddg'),
                (lambda: from_bing(name),           'bing'),
                (lambda: from_yellowpages(name),    'yellowpages'),
                (lambda: from_variations(name, slug), 'variation'),
            ]:
                count = 0
                try:
                    for d in src_fn():
                        candidates.append((d, src_name))
                        count += 1
                except Exception:
                    pass
                per_source[src_name] = count
                time.sleep(random.uniform(0.2, 0.5))

            unique_doms = sorted({d for d, _ in candidates})
            log.info(f"  Sources: {per_source}  | Unique candidates: {len(unique_doms)}")
            if unique_doms:
                log.info(f"    {unique_doms[:6]}")

            result = pick_best(candidates, name, slug=slug)

            # --- TIER 2: BROWSER PASS ---
            if result['confidence'] != 'HIGH' and sb is not None:
                log.info(f"  Tier-1 score={result['score']} ({result['confidence']}) -> Opening Search Intervention...")
                try:
                    # Go STRAIGHT to the human-led search
                    found_domains = from_browser_search(sb, name)
                    
                    if found_domains and found_domains[0] == "__RESTART_BROWSER__":
                        log.warning("  [RECOVERY] Attempting to re-initialize browser...")
                        # This will trigger a restart of the loop with a fresh SB in a real implementation
                        # For now, we skip this store and the user can just restart if it persists.
                        continue

                    if found_domains:
                        if found_domains[0] == "__SKIP__":
                            continue
                        if found_domains[0] == "__NONE__":
                            result = {'domain': '', 'score': 0, 'confidence': 'LOW', 'reasons': ['USER_MARKED_NONE'], 'sources': 'interactive'}
                        else:
                            result = {'domain': found_domains[0], 'score': 200, 'confidence': 'HIGH', 'reasons': ['USER_CONFIRMED'], 'sources': 'browser_search|interactive'}
                    else:
                        log.info("  Checking background candidates...")
                        browser_result = pick_best_browser(sb, candidates, name, slug=slug, max_verify=3)
                        if browser_result['score'] > result['score']:
                            result = browser_result
                            result['sources'] = (result.get('sources', '') + '|browser_verified').strip('|')
                except Exception as b_err:
                    log.error(f"  [BROWSER ERROR] {b_err}")
                    log.info("  Continuing with background candidates only...")

            log.info(f"  Final verdict: {result['domain'] or '—'} score={result['score']} {result['confidence']}")
            _save_result(store, result, results, review_rows, checkpoint)
            
            # Save periodic manual review file (Non-blocking)
            write_manual_review(review_rows)

            # No sleep here - move to next store instantly!

    # ── Manual review CSV ──
    write_manual_review(review_rows)

    # ── Summary ────────────────────────────────────────────────────────────
    high   = sum(1 for r in results if r.get('confidence') == 'HIGH')
    medium = sum(1 for r in results if r.get('confidence') == 'MEDIUM')
    low    = sum(1 for r in results if r.get('confidence') == 'LOW')
    log.info("\n" + "=" * 60)
    log.info(f"Total processed:   {len(results)}")
    log.info(f"  HIGH (auto):     {high}")
    log.info(f"  MEDIUM (review): {medium}")
    log.info(f"  LOW (no site):   {low}")
    log.info(f"Output:            {DOMAINS_CSV}")
    log.info(f"Manual review CSV: {MANUAL_REVIEW_CSV}")
    log.info("=" * 60)

    if CHECKPOINT.exists():
        CHECKPOINT.unlink()


def _save_result(store: dict, result: dict, results: list, review_rows: list, checkpoint: dict):
    domain = result['domain']
    confidence = result['confidence']
    record = {
        'store_name':     store['store_name'],
        'store_name_key': store.get('store_name_key', ''),
        'seller_id':      store['seller_id'],
        'store_url':      store['store_url'],
        'store_slug':     store.get('store_slug', ''),
        'num_items':      store.get('num_items', ''),
        'flags':          store.get('flags', ''),
        'website':        domain,
        'confidence':     confidence,
        'domain_score':   result['score'],
        'domain_method':  result['sources'],
        'verification_reasons': '|'.join(result['reasons']),
        'all_candidates': json.dumps(result.get('all_scored', []))[:1000],
        'marketplace_only': 'TRUE' if confidence == 'LOW' else 'FALSE',
    }
    
    if confidence == 'HIGH':
        results.append(record)
        write_csv(results)
    else:
        # LOW and MEDIUM go to the review list
        review_rows.append(record)
        write_manual_review(review_rows)
    
    checkpoint[store['seller_id']] = domain
    save_checkpoint(checkpoint)


def write_manual_review(review_rows: list[dict]):
    """Write MEDIUM and LOW confidence rows for human eyes."""
    if not review_rows:
        return
    fields = [
        'store_name', 'website', 'confidence', 'domain_score',
        'verification_reasons', 'domain_method', 'all_candidates',
        'seller_id', 'store_url', 'num_items',
    ]
    with open(MANUAL_REVIEW_CSV, 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction='ignore')
        w.writeheader()
        w.writerows(review_rows)


if __name__ == "__main__":
    main()
