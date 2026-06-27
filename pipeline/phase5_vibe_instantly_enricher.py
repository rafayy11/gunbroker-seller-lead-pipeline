#!/usr/bin/env python3
"""
Phase 5 Extended — Email Enricher with Vibe + Instantly (v6)

Enrichment tiers per store:
  1. Apollo      → decision-maker name + email reveal
  1b. Instantly  → email finder via domain
  1c. Vibe       → B2B prospecting API (up to 5 keys, round-robin)
  2. Scrape      → requests-based (home + contact/about/team sub-pages)
  3. DDG         → DuckDuckGo search for "@domain.com" emails
  4. Generic     → construct prefixes, parallel SMTP verify
"""

import csv
import json
import re
import smtplib
import socket
import sys
import time
import random
import logging
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlparse, urljoin, quote_plus

socket.setdefaulttimeout(15)

import requests
from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).parent.parent))
from pipeline.config import (
    DOMAINS_CSV, ENRICHED_CSV,
    APOLLO_SEARCH_KEY, APOLLO_ENRICH_KEY,
    INSTANTLY_KEY, VIBE_KEYS,
    MIN_DELAY, MAX_DELAY,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s │ %(levelname)-5s │ %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("phase5_vext")

# Use separate output files
INSTANTLY_VIBE_CSV = ENRICHED_CSV.parent / "instantly_vibe_enriched_stores.csv"
CHECKPOINT_FILE = ENRICHED_CSV.parent / "phase5_vibe_instantly_checkpoint.json"

EMAIL_RE  = re.compile(r'[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}')
EMAIL_SLOTS = 5
WORKERS     = 12
ENABLE_BROWSER_FALLBACK = False

_VALID_TLDS = frozenset([
    'com', 'net', 'org', 'edu', 'gov', 'mil', 'int', 'biz', 'info', 'name',
    'pro', 'mobi', 'store', 'shop', 'online', 'tech', 'email', 'site',
    'io', 'co', 'me', 'tv', 'cc', 'us', 'uk', 'ca', 'au', 'de', 'fr',
    'es', 'it', 'nl', 'br', 'mx', 'in', 'nz', 'ie', 'at', 'ch', 'be',
    'se', 'no', 'dk', 'fi', 'pl', 'jp', 'ru', 'za',
])

GENERIC_PREFIXES = [
    'info', 'contact', 'sales', 'admin', 'hello',
    'support', 'purchasing', 'orders', 'billing', 'shop',
]

ALL_GENERIC = frozenset(GENERIC_PREFIXES + [
    'team', 'office', 'service', 'help', 'store', 'mail',
])

_cache_lock   = threading.Lock()
_credits_lock = threading.Lock()
_write_lock   = threading.Lock()
_BROWSER_SEM  = threading.Semaphore(2)
_VIBE_LOCK    = threading.Lock()
_vibe_key_idx = 0

MX_CACHE:   dict[str, str | None] = {}
SMTP_CACHE: dict[str, str]        = {}
_local = threading.local()

class CreditTracker:
    def __init__(self, apollo_budget: int = 8000):
        self._budget = apollo_budget
        self._spent  = 0

    def can_use_apollo(self) -> bool:
        with _credits_lock:
            return self._spent < self._budget

    def record_apollo(self, n: int = 1):
        with _credits_lock:
            self._spent += n

    @property
    def spent(self) -> int:
        with _credits_lock:
            return self._spent

CREDITS = CreditTracker()

_CF_MARKERS = [
    "just a moment", "checking your browser", "cf-challenge",
    "enable javascript and cookies", "ray id",
]
_CAPTCHA_MARKERS = [
    "hcaptcha", "h-captcha", "g-recaptcha", "recaptcha/api",
    "i am not a robot", "i'm not a robot",
]

def _session() -> requests.Session:
    if not hasattr(_local, 'session'):
        s = requests.Session()
        s.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        })
        _local.session = s
    return _local.session

def _fetch(url: str, timeout: int = 12) -> str | None:
    try:
        r = _session().get(url, timeout=timeout, allow_redirects=True)
        if r.status_code == 403:
            return 'BLOCKED'
        if not r.ok:
            return None
        text = r.text
        lower = text.lower()
        if any(m in lower for m in _CF_MARKERS):
            return 'BLOCKED'
        return text
    except Exception:
        return None

def _has_visual_captcha(html: str, sb=None) -> bool:
    lower = (html or '').lower()
    if any(m in lower for m in _CAPTCHA_MARKERS):
        return True
    if sb:
        try:
            if sb.is_element_visible('div.h-captcha'):           return True
            if sb.is_element_visible("iframe[src*='hcaptcha']"): return True
            if sb.is_element_visible('div.g-recaptcha'):         return True
        except Exception:
            pass
    return False

def _load_checkpoint() -> dict:
    if CHECKPOINT_FILE.exists():
        try:
            return json.loads(CHECKPOINT_FILE.read_text())
        except Exception:
            pass
    return {}

def _save_checkpoint(key: str, result: dict):
    with _write_lock:
        data = _load_checkpoint()
        data[key] = result
        CHECKPOINT_FILE.write_text(json.dumps(data, indent=2))

def _plausible(email: str) -> bool:
    if not email:
        return False
    email = email.strip().lower()
    if not EMAIL_RE.fullmatch(email) or email.count('@') != 1:
        return False
    local, domain = email.split('@', 1)
    ll, ld = local.lower(), domain.lower()

    if any(x in ld for x in ('example.com', 'sentry.io', 'wixpress.com', 'godaddy', 'cloudflare')):
        return False
    if re.search(r'\.(png|jpg|gif|webp|svg|woff|ttf|css|js|ico)$', ld):
        return False
    if any(x in ll for x in ('example', 'your', 'test', 'sample', 'demo',
                              'placeholder', 'firstname', 'lastname', 'email')):
        return False
    if len(local) < 1 or len(local) > 64:
        return False
    if ll.isdigit() or ll.startswith('.') or ll.endswith('.') or '..' in ll:
        return False
    if re.search(r'(\d{3}[-.\s]?){2}\d{4}', ll):
        return False
    if ',' in ll or ' or ' in ll:
        return False
    labels = ld.split('.')
    if len(labels) < 2:
        return False
    tld = labels[-1]
    if tld not in _VALID_TLDS:
        return False
    for label in labels:
        if not label or label.startswith('-') or label.endswith('-'):
            return False
    return True

def _deobfuscate(t: str) -> str:
    for pat, sub in [
        (r'\[at\]', '@'), (r'\(at\)', '@'), (r' at ', '@'), (r' AT ', '@'),
        (r'\[dot\]', '.'), (r'\(dot\)', '.'), (r' dot ', '.'), (r' DOT ', '.'),
    ]:
        t = re.sub(pat, sub, t, flags=re.IGNORECASE)
    t = re.sub(r'\s*@\s*', '@', t)
    return t

_TITLE_RE = re.compile(
    r"(President|Owner|Founder|CEO|Manager|Operations|Director|Marketing|Sales|Inventory|Ecommerce)",
    re.IGNORECASE,
)
_NAME_RE = re.compile(r"([A-Z][a-z]+ [A-Z][a-z]+)")

def _extract_emails(html: str, domain: str) -> list[dict]:
    soup = BeautifulSoup(html, 'lxml')
    for tag in soup(['script', 'style']):
        tag.decompose()

    found: list[dict] = []
    seen: set[str] = set()

    def _add(email: str, name: str = '', role: str = ''):
        e = email.strip().lower()
        if e and e not in seen and _plausible(e):
            seen.add(e)
            found.append({'email': e, 'name': name, 'role': role})

    for a in soup.find_all('a', href=True):
        href = a['href']
        if href.lower().startswith('mailto:'):
            _add(_deobfuscate(href.split(':', 1)[1].split('?')[0]),
                 name=a.get_text(strip=True))

    for tag in soup.find_all(True):
        for val in tag.attrs.values():
            if isinstance(val, str):
                for m in EMAIL_RE.finditer(_deobfuscate(val)):
                    _add(m.group(0))

    text = _deobfuscate(soup.get_text(separator=' ', strip=True))
    for m in EMAIL_RE.finditer(text):
        if m.group(0).lower() in seen or not _plausible(m.group(0)):
            continue
        ctx = text[max(0, m.start() - 60): m.end() + 40].replace('\n', ' ')
        title_m = _TITLE_RE.search(ctx)
        name_m  = _NAME_RE.search(re.sub(r'\S+@\S+', '', ctx))
        _add(m.group(0),
             name=name_m.group(0) if name_m else '',
             role=title_m.group(0).capitalize() if title_m else '')

    return found

def _sanitize_person_name(name: str) -> str:
    n = (name or '').strip()
    if not n:
        return ''
    if '@' in n:
        return ''
    if re.search(r'(contact us|details total|register search)', n, re.IGNORECASE):
        return ''
    n = re.sub(r'^(email:)\s*', '', n, flags=re.IGNORECASE).strip()
    return n if len(n) <= 80 else n[:80]

def _get_mx(domain: str) -> str | None:
    with _cache_lock:
        if domain in MX_CACHE:
            return MX_CACHE[domain]
    mx = None
    try:
        import dns.resolver
        res = dns.resolver.Resolver()
        res.timeout = 5
        res.lifetime = 8
        records = res.resolve(domain, 'MX')
        mx = str(sorted(records, key=lambda r: r.preference)[0].exchange).rstrip('.')
    except Exception:
        pass
    with _cache_lock:
        MX_CACHE[domain] = mx
    return mx

def smtp_verify(email: str) -> str:
    """Returns: 'accepted' | 'graylisted' | 'rejected' | 'unknown'"""
    with _cache_lock:
        if email in SMTP_CACHE:
            return SMTP_CACHE[email]
    domain = email.split('@', 1)[1].lower()
    mx = _get_mx(domain)
    if not mx:
        result = 'unknown'
    else:
        try:
            with smtplib.SMTP(timeout=8) as s:
                s.connect(mx, 25)
                s.ehlo('verify.local')
                s.mail('probe@probe.local')
                code, _ = s.rcpt(email)
                if code == 250:
                    result = 'accepted'
                elif code in (421, 450, 451, 452):
                    result = 'graylisted'
                else:
                    result = 'rejected'
        except Exception:
            result = 'unknown'
    with _cache_lock:
        SMTP_CACHE[email] = result
    return result

def _verify_generics(domain: str) -> list[dict]:
    candidates = [f"{p}@{domain}" for p in GENERIC_PREFIXES if _plausible(f"{p}@{domain}")]
    accepted, graylisted = [], []

    with ThreadPoolExecutor(max_workers=len(candidates)) as ex:
        futures = {ex.submit(smtp_verify, c): c for c in candidates}
        for fut in as_completed(futures):
            email  = futures[fut]
            status = fut.result()
            lead   = {'email': email, 'name': '', 'role': '', 'smtp': status}
            if status == 'accepted':
                accepted.append(lead)
            elif status == 'graylisted':
                graylisted.append(lead)

    return accepted or graylisted

# ─── INSTANTLY Integration ────────────────────────────────────────────────────

def _instantly_find_emails(domain: str) -> list[dict]:
    """
    Search Instantly API for emails from domain.
    API: https://api.instantly.ai/api/v1/email-finder
    """
    if not INSTANTLY_KEY:
        return []
    
    try:
        # Instantly format: base64(email_key:password)
        headers = {
            "Authorization": f"Bearer {INSTANTLY_KEY}",
            "Content-Type": "application/json",
        }
        
        response = requests.post(
            "https://api.instantly.ai/api/v1/email-finder",
            json={
                "company_domain": domain,
                "first_name": "",
                "last_name": "",
            },
            headers=headers,
            timeout=10,
        )
        
        if response.ok:
            data = response.json()
            found = []
            
            # Instantly returns a list of possible emails
            if isinstance(data, dict) and "emails" in data:
                for email_info in data.get("emails", []):
                    if isinstance(email_info, dict):
                        email = email_info.get("email", "").lower()
                    else:
                        email = str(email_info).lower()
                    
                    if _plausible(email):
                        found.append({
                            'email': email,
                            'name': email_info.get("name", "") if isinstance(email_info, dict) else "",
                            'role': 'email_finder',
                        })
            
            if found:
                log.info(f"  ↳ Instantly found {len(found)} email(s) for {domain}")
            return found
    except Exception as e:
        log.debug(f"  Instantly error for {domain}: {e}")
    
    return []

# ─── VIBE Integration (Round-robin keys) ─────────────────────────────────────

_vibe_key_idx = 0

def _get_next_vibe_key() -> str | None:
    """Round-robin through available Vibe keys."""
    global _vibe_key_idx
    active_keys = [k for k in VIBE_KEYS if k]
    if not active_keys:
        return None
    
    with _VIBE_LOCK:
        idx = _vibe_key_idx % len(active_keys)
        _vibe_key_idx = (idx + 1) % len(active_keys)
        return active_keys[idx]

def _vibe_find_person(domain: str, company_name: str = "") -> dict | None:
    """
    Search Vibe Prospecting API (Explorium) for decision-makers.
    Returns: {'name': ..., 'email': ..., 'title': ...} or None
    """
    key = _get_next_vibe_key()
    if not key:
        return None
    
    try:
        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        }
        
        # Vibe search by domain and company name
        response = requests.post(
            "https://api.vibeprosecting.com/v1/search",
            json={
                "company_domain": domain,
                "company_name": company_name,
                "titles": ["owner", "ceo", "founder", "manager"],
                "limit": 5,
            },
            headers=headers,
            timeout=10,
        )
        
        if response.ok:
            data = response.json()
            if isinstance(data, dict) and "results" in data:
                results = data.get("results", [])
                if results and isinstance(results[0], dict):
                    person = results[0]
                    email = (person.get("email") or "").lower()
                    if _plausible(email):
                        log.info(f"  ↳ Vibe found {person.get('name', 'person')} ({email})")
                        return {
                            'email': email,
                            'name': person.get('name', ''),
                            'role': person.get('title', ''),
                            'all_emails': [email],
                        }
    except Exception as e:
        log.debug(f"  Vibe error for {domain}: {e}")
    
    return None

# ─── Apollo ───────────────────────────────────────────────────────────────────

def _apollo_find_person(domain: str, num_items: int) -> dict | None:
    if not APOLLO_SEARCH_KEY or not CREDITS.can_use_apollo():
        return None

    OPERATIONAL = ["operations manager", "general manager", "e-commerce manager",
                   "inventory manager", "store manager"]
    OWNER       = ["owner", "founder", "president", "ceo", "proprietor"]
    tiers = [OPERATIONAL, OWNER] if num_items >= 2000 else [OWNER, OPERATIONAL]

    headers = {"Cache-Control": "no-cache", "Content-Type": "application/json"}
    for title_list in tiers:
        try:
            r = requests.post(
                "https://api.apollo.io/v1/people/search",
                json={"api_key": APOLLO_SEARCH_KEY,
                      "q_organization_domains": domain,
                      "person_titles": title_list},
                headers=headers, timeout=15,
            )
            time.sleep(random.uniform(MIN_DELAY, MAX_DELAY))
            if r.ok:
                people = r.json().get('people', [])
                if people:
                    return people[0]
        except Exception:
            continue
    return None

def _apollo_reveal(person_id: str) -> dict:
    if not APOLLO_ENRICH_KEY:
        return {}
    try:
        r = requests.post(
            "https://api.apollo.io/v1/people/match",
            json={"api_key": APOLLO_ENRICH_KEY, "id": person_id,
                  "reveal_personal_emails": True},
            timeout=15,
        )
        if r.ok:
            p = r.json().get('person', {}) or {}
            CREDITS.record_apollo(1)
            name     = f"{p.get('first_name', '')} {p.get('last_name', '')}".strip()
            personal = [e.lower() for e in (p.get('personal_emails') or []) if e]
            work     = (p.get('email') or '').lower()
            all_e    = list(dict.fromkeys([*personal, work]))
            return {
                'email':      personal[0] if personal else work,
                'name':       name,
                'role':       p.get('title', ''),
                'all_emails': [e for e in all_e if '@' in e],
            }
    except Exception:
        pass
    return {}

def _name_permutations(first: str, last: str, domain: str) -> list[str]:
    f, l = first.lower().strip(), last.lower().strip()
    if not f or not l:
        return []
    return list(dict.fromkeys(filter(_plausible, [
        f"{f}@{domain}",
        f"{f}.{l}@{domain}",
        f"{f}{l}@{domain}",
        f"{f[0]}{l}@{domain}",
        f"{f[0]}.{l}@{domain}",
        f"{l}.{f}@{domain}",
        f"{l}@{domain}",
    ])))

def _find_email_by_name(first: str, last: str, domain: str) -> str | None:
    perms = _name_permutations(first, last, domain)
    if not perms:
        return None
    with ThreadPoolExecutor(max_workers=min(len(perms), 7)) as ex:
        futures = {ex.submit(smtp_verify, p): p for p in perms}
        for fut in as_completed(futures):
            if fut.result() == 'accepted':
                return futures[fut]
    return None

# ─── Web Scraping ─────────────────────────────────────────────────────────────

_SUB_KEYWORDS = ['contact', 'about', 'team', 'staff', 'management', 'who we are']

def _sub_links(html: str, home_url: str, domain: str, seen: set) -> list[str]:
    try:
        soup = BeautifulSoup(html, 'lxml')
    except Exception:
        return []
    links = []
    for a in soup.find_all('a', href=True):
        if any(kw in a['href'].lower() or kw in a.get_text().lower()
               for kw in _SUB_KEYWORDS):
            try:
                full   = urljoin(home_url, a['href'])
                netloc = urlparse(full).netloc.lower()
            except Exception:
                continue
            if (domain in netloc or netloc.endswith('.' + domain)) and full not in seen:
                links.append(full)
                seen.add(full)
    return links

def _scrape_requests(domain: str) -> tuple[list[dict], bool]:
    found:       list[dict] = []
    seen_emails: set[str]   = set()
    seen_urls:   set[str]   = set()
    cf_blocked               = False

    def _absorb(leads):
        for l in leads:
            if l['email'] not in seen_emails:
                seen_emails.add(l['email'])
                found.append(l)

    home_html = None
    home_url  = None
    for base in [f"https://{domain}", f"https://www.{domain}",
                 f"http://{domain}",  f"http://www.{domain}"]:
        if base in seen_urls:
            continue
        seen_urls.add(base)
        result = _fetch(base)
        if result == 'BLOCKED':
            cf_blocked = True
        elif result:
            home_html = result
            home_url  = base
            _absorb(_extract_emails(result, domain))
            break

    if not home_url:
        return [], cf_blocked

    for url in _sub_links(home_html, home_url, domain, seen_urls)[:4]:
        result = _fetch(url)
        if result and result != 'BLOCKED':
            _absorb(_extract_emails(result, domain))
        if len(found) >= 12:
            break

    return found, False

def _scrape_browser(domain: str) -> list[dict]:
    try:
        from seleniumbase import SB
    except ImportError:
        log.warning("seleniumbase not installed — skipping browser fallback")
        return []

    found:       list[dict] = []
    seen_emails: set[str]   = set()

    def _absorb(leads):
        for l in leads:
            if l['email'] not in seen_emails:
                seen_emails.add(l['email'])
                found.append(l)

    home_url = f"https://{domain}"

    with _BROWSER_SEM:
        try:
            with SB(uc=True, headless=True, block_images=True) as sb:
                sb.open(home_url)
                sb.sleep(2)
                src = sb.get_page_source()
                if _has_visual_captcha(src, sb):
                    log.warning(f"  !! Visual captcha on {domain} (headless) — switching to visible browser")
                    raise RuntimeError("visual_captcha")
                _absorb(_extract_emails(src, domain))
                seen = {home_url}
                for url in _sub_links(src, home_url, domain, seen)[:3]:
                    try:
                        sb.open(url)
                        sb.sleep(1)
                        _absorb(_extract_emails(sb.get_page_source(), domain))
                    except Exception:
                        continue
                    if len(found) >= 10:
                        break
                return found
        except RuntimeError as e:
            if 'visual_captcha' not in str(e):
                log.debug(f"  headless browser error on {domain}: {e}")
                return []
        except Exception as e:
            log.debug(f"  headless browser error on {domain}: {e}")
            return []

        try:
            with SB(uc=True, headless=False) as sb:
                sb.open(home_url)
                sb.sleep(3)
                if _has_visual_captcha(sb.get_page_source(), sb):
                    log.warning(
                        f"  !! CAPTCHA at {domain} — solve it in the browser. "
                        "Auto-continuing in 90 seconds."
                    )
                    for tick in range(9, 0, -1):
                        time.sleep(10)
                        try:
                            if not _has_visual_captcha(sb.get_page_source(), sb):
                                log.info(f"  Captcha solved at {domain}")
                                break
                        except Exception:
                            break
                        log.info(f"  Captcha wait: ~{tick * 10}s remaining for {domain}")
                _absorb(_extract_emails(sb.get_page_source(), domain))
        except Exception as e:
            log.debug(f"  visible browser error on {domain}: {e}")

    return found

def _ddg_search(domain: str) -> list[dict]:
    query = f'"{domain}" email contact'
    url   = f"https://html.duckduckgo.com/html/?q={quote_plus(query)}"
    html  = _fetch(url)
    if not html or html == 'BLOCKED':
        return []
    found: list[dict] = []
    seen:  set[str]   = set()
    for m in EMAIL_RE.finditer(html):
        email = m.group(0).lower()
        if email.endswith('@' + domain) and _plausible(email) and email not in seen:
            seen.add(email)
            found.append({'email': email, 'name': '', 'role': ''})
    return found

# ─── Lead selection ───────────────────────────────────────────────────────────

def _pick_best(leads: list[dict], domain: str, num_items: int) -> dict:
    if not leads:
        return {}
    same = [l for l in leads if l['email'].endswith('@' + domain)]
    personal_same = [l for l in same if l['email'].split('@')[0].lower() not in ALL_GENERIC]
    personal_any = [l for l in leads if l['email'].split('@')[0].lower() not in ALL_GENERIC]
    generic_same = [l for l in same if l['email'].split('@')[0].lower() in ALL_GENERIC]

    PRIMARY   = (['operations', 'manager', 'director', 'ecommerce']
                 if num_items >= 2000
                 else ['owner', 'president', 'ceo', 'founder'])
    SECONDARY = (['owner', 'president', 'ceo']
                 if num_items >= 2000
                 else ['manager', 'operations'])

    for l in personal_same:
        if any(kw in (l.get('role') or '').lower() for kw in PRIMARY):   return l
    for l in personal_same:
        if any(kw in (l.get('role') or '').lower() for kw in SECONDARY): return l
    if personal_same:
        return personal_same[0]
    if personal_any:
        return personal_any[0]
    if generic_same:
        return generic_same[0]
    return {}

# ─── Core enrichment ──────────────────────────────────────────────────────────

def enrich_store(store: dict) -> dict:
    name   = store.get('store_name', '')
    domain = (store.get('website') or '').strip().lower()
    items  = int(store.get('num_items') or 0)

    empty = {
        'store_name': name,
        'website':    store.get('website', ''),
        'num_items':  store.get('num_items', ''),
        'seller_id': store.get('seller_id', ''),
        'store_url': store.get('store_url', ''),
        'flags': store.get('flags', ''),
        'confidence': store.get('confidence', ''),
        'verification_reasons': store.get('verification_reasons', ''),
        'marketplace_only': store.get('marketplace_only', ''),
        'person_name':  '',
        'person_title': '',
        'email': '',
        'email_confidence': 'none',
        'email_type':   'none',
        'all_emails': '',
        **{f'email_{i+1}': '' for i in range(EMAIL_SLOTS)},
    }

    if not domain or store.get('marketplace_only', '').strip().upper() == 'TRUE':
        return empty

    all_leads: list[dict] = []
    seen:      set[str]   = set()

    def _add(leads: list[dict], source: str):
        for l in leads:
            e = (l.get('email') or '').strip().lower()
            if e and e not in seen:
                seen.add(e)
                all_leads.append({**l, 'email': e, 'source': source})

    # ── Tier 1a: Apollo ──────────────────────────────────────────────────────
    if items >= 200 and CREDITS.can_use_apollo():
        person = _apollo_find_person(domain, items)
        if person:
            res = _apollo_reveal(person.get('id', ''))
            if res.get('email'):
                _add([res], 'apollo')
                _add([{'email': e, 'name': res['name'], 'role': res['role']}
                      for e in res.get('all_emails', []) if e != res['email']], 'apollo')
            else:
                first = (person.get('first_name') or '').strip()
                last  = (person.get('last_name')  or '').strip()
                if first and last:
                    log.info(f"  → Name found ({first} {last}), trying permutations for {domain}")
                    email = _find_email_by_name(first, last, domain)
                    if email:
                        _add([{'email': email, 'name': f"{first} {last}",
                               'role': person.get('title', '')}], 'apollo_permutation')

    # ── Tier 1b: Instantly ───────────────────────────────────────────────────
    if len(all_leads) < 3:
        _add(_instantly_find_emails(domain), 'instantly')

    # ── Tier 1c: Vibe ───────────────────────────────────────────────────────
    if len(all_leads) < 3:
        vibe_result = _vibe_find_person(domain, name)
        if vibe_result:
            _add([vibe_result], 'vibe')

    # ── Tier 2: Web scraping ─────────────────────────────────────────────────
    if len(all_leads) < 3:
        scraped, cf_blocked = _scrape_requests(domain)
        _add(scraped, 'scrape')
        if cf_blocked and len(all_leads) < 3 and ENABLE_BROWSER_FALLBACK:
            log.info(f"  → CF-blocked, trying browser for {domain}")
            _add(_scrape_browser(domain), 'browser')

    # ── Tier 3: DuckDuckGo search ────────────────────────────────────────────
    if len(all_leads) < 2:
        _add(_ddg_search(domain), 'ddg')

    # ── Tier 4: Generic + SMTP verify ────────────────────────────────────────
    if not all_leads or all(l['email'].split('@')[0].lower() in ALL_GENERIC
                            for l in all_leads):
        log.info(f"  → Running SMTP verify for generic prefixes on {domain}")
        verified = _verify_generics(domain)
        _add(verified, 'generic_smtp')

    if not all_leads:
        return empty

    # Keep only SMTP-authenticated leads
    verified_leads = []
    for lead in all_leads:
        status = lead.get('smtp') or smtp_verify(lead['email'])
        if status in ('accepted', 'graylisted'):
            lead['smtp'] = status
            verified_leads.append(lead)
    if not verified_leads:
        return empty

    # Never use off-domain generic emails as primary
    filtered_leads = []
    for lead in verified_leads:
        local = lead['email'].split('@', 1)[0].lower()
        email_domain = lead['email'].split('@', 1)[1].lower()
        same_domain = (email_domain == domain or email_domain.endswith('.' + domain))
        if local in ALL_GENERIC and not same_domain:
            continue
        filtered_leads.append(lead)
    verified_leads = filtered_leads
    if not verified_leads:
        return empty

    best        = _pick_best(verified_leads, domain, items)
    if not best:
        return empty
    email_local = best['email'].split('@')[0].lower()
    email_type  = 'generic' if email_local in ALL_GENERIC else 'enriched'
    email_conf  = 'HIGH' if best.get('smtp') == 'accepted' else 'MEDIUM'

    out = {**empty,
           'person_name':  _sanitize_person_name(best.get('name', '')),
           'person_title': best.get('role', ''),
           'email': best['email'],
           'email_confidence': email_conf,
           'email_type':   email_type,
           'all_emails': ' | '.join(
               f"{_sanitize_person_name(l.get('name',''))} ({l.get('role','')}) <{l['email']}>".strip()
               for l in verified_leads
           ).strip(' |')
           }
    for i, lead in enumerate(verified_leads[:EMAIL_SLOTS]):
        out[f'email_{i+1}'] = lead['email']
    return out

# ─── Output ───────────────────────────────────────────────────────────────────

OUTPUT_FIELDS = [
    'store_name', 'website', 'num_items',
    'seller_id', 'store_url', 'flags', 'confidence', 'verification_reasons', 'marketplace_only',
    'person_name', 'person_title', 'email', 'email_confidence', 'email_type', 'all_emails',
    *[f'email_{i+1}' for i in range(EMAIL_SLOTS)],
]

def _write_csv(rows: list[dict]):
    with open(INSTANTLY_VIBE_CSV, 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=OUTPUT_FIELDS, extrasaction='ignore')
        w.writeheader()
        w.writerows(rows)

# ─── Main ─────────────────────────────────────────────────────────────────────

def main():
    log.info("Phase 5 Extended — Email Enrichment with Instantly + Vibe")
    if not DOMAINS_CSV.exists():
        log.error(f"Not found: {DOMAINS_CSV}")
        sys.exit(1)

    with open(DOMAINS_CSV) as f:
        stores = list(csv.DictReader(f))

    stores.sort(key=lambda x: int(x.get('num_items') or 0), reverse=True)
    log.info(f"Loaded {len(stores)} stores")

    checkpoint   = _load_checkpoint()
    pending      = [s for s in stores if s.get('seller_id', '') not in checkpoint]
    results_map  = dict(checkpoint)
    completed    = len(stores) - len(pending)
    total        = len(stores)
    counter_lock = threading.Lock()

    log.info(f"Checkpoint: {completed} done, {len(pending)} to go")

    def _key(s): return s.get('seller_id', s.get('store_name', ''))

    def process(store: dict):
        nonlocal completed
        result = enrich_store(store)
        sid    = _key(store)
        _save_checkpoint(sid, result)

        with counter_lock:
            completed += 1
            results_map[sid] = result
            found = result.get('email_1', '—')
            etype = result.get('email_type', '')
            log.info(f"[{completed}/{total}] {store.get('store_name','')} "
                     f"({etype}) → {found}")
            if completed % 10 == 0 or completed == total:
                ordered = [results_map[_key(s)] for s in stores if _key(s) in results_map]
                _write_csv(ordered)

    with ThreadPoolExecutor(max_workers=WORKERS) as executor:
        futures = {executor.submit(process, s): s for s in pending}
        for future in as_completed(futures):
            try:
                future.result()
            except Exception as e:
                s = futures[future]
                log.error(f"Worker failed on {s.get('store_name','')}: {e}")

    ordered  = [results_map[_key(s)] for s in stores if _key(s) in results_map]
    _write_csv(ordered)

    enriched = sum(1 for r in ordered if r.get('email_1'))
    generic  = sum(1 for r in ordered if r.get('email_type') == 'generic')
    log.info(
        f"Done. {enriched}/{total} stores with email — "
        f"{enriched - generic} enriched personal, {generic} verified generic. "
        f"Apollo credits used: {CREDITS.spent}."
    )

if __name__ == "__main__":
    main()
