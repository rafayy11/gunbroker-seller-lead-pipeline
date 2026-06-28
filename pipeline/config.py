import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).parent.parent
load_dotenv(BASE_DIR / ".env")

# ─── API Keys ────────────────────────────────────────────────────────────────

APOLLO_SEARCH_KEY  = os.getenv("APOLLO_SEARCH_KEY")
APOLLO_ENRICH_KEY  = os.getenv("APOLLO_ENRICH_KEY")
INSTANTLY_KEY      = os.getenv("INSTANTLY_KEY")

# Vibe Prospecting / Explorium. VIBE_API_KEY_N is accepted as a legacy alias
# because older local templates used that name.
VIBE_KEYS = [
    os.getenv("VIBE_KEY_1") or os.getenv("VIBE_API_KEY_1"),
    os.getenv("VIBE_KEY_2") or os.getenv("VIBE_API_KEY_2"),
    os.getenv("VIBE_KEY_3") or os.getenv("VIBE_API_KEY_3"),
    os.getenv("VIBE_KEY_4") or os.getenv("VIBE_API_KEY_4"),
    os.getenv("VIBE_KEY_5") or os.getenv("VIBE_API_KEY_5"),
]

# ─── Thresholds & Segments ───────────────────────────────────────────────────

MIN_ITEMS = 25   # flag anything below this

VOLUME_SEGMENTS = [
    ("low_volume",        25,    200),
    ("mid_volume",       201,    800),
    ("high_volume",      801,   2000),
    ("very_high_volume", 2001,  3500),
    ("max_volume",       3501, 10000),
]

# ─── Target Decision Maker Titles ────────────────────────────────────────────

DECISION_MAKER_TITLES = [
    "owner", "co-owner", "proprietor",
    "store manager", "general manager",
    "operations manager",
    "president", "ceo", "founder",
]

# Apollo title filters (used in API search)
APOLLO_TITLE_KEYWORDS = [
    "operations manager", "general manager", "store manager", 
    "e-commerce manager", "inventory manager",
    "owner", "founder", "president", "ceo",
]

APOLLO_SENIORITIES = ["owner", "founder", "c_suite", "president"]

# ─── Marketplace Domains to Exclude from Domain Search ───────────────────────

MARKETPLACE_DOMAINS = {
    # Gun marketplaces
    "gunbroker.com", "armslist.com", "gungenius.com",
    "gunsamerica.com", "guns.com", "proxibid.com",
    "rockislandauction.com", "gunsinternational.com",
    "armsbid.com", "classicfirearms.com", "cabelas.com",
    "sportsmansguide.com", "cheaperthandirt.com",
    "budsgunshop.com", "primaryarms.com", "cashforarms.com",
    # Social / generic platforms
    "facebook.com", "instagram.com", "twitter.com", "x.com",
    "youtube.com", "yelp.com", "yellowpages.com",
    "linkedin.com", "reddit.com", "pinterest.com", "tiktok.com",
    # Directories / aggregators / Q&A
    "mapquest.com", "bbb.org", "manta.com",
    "gunstoredirectory.com", "fflgundealers.net", "outdooranalytics.com", "fflunleashed.com",
    "silencershop.com", "kygunco.com", "sportsmansoutdoorsuperstore.com", "gunmade.com",
    "ffls.com", "gunstoresnearby.com", "bluebookofgunvalues.com", "chamberofcommerce.com",
    "gun-guard.com", "taylorsfirearms.com", "fflapi.com", "actionfirearmsflorida.com",
    "henryusa.com", "atlanticfirearms.com", "grabagun.com", "lockedloaded.com",
    "usedguns.com", "palmettostatearmory.com", "brownells.com", "midwayusa.com",
    "tripadvisor.com", "wikipedia.org", "quora.com",
    # E-commerce / classifieds
    "ebay.com", "amazon.com", "etsy.com", "craigslist.org",
    "alibaba.com", "shopify.com",
    # Forums / blogs
    "gunboards.com", "thefirearmforum.com", "ar15.com",
    "thefiringline.com", "indianagunowners.com",
}

GENERIC_EMAIL_PREFIXES = ["info", "contact", "sales", "admin", "hello", "support"]

# ─── Paths ───────────────────────────────────────────────────────────────────

BASE_DIR         = Path(__file__).parent.parent
INPUT_CSV        = BASE_DIR / "gunbroker_stores.csv"
INTERMEDIATE_DIR = BASE_DIR / "intermediate"
OUTPUT_DIR       = BASE_DIR / "output"

CLEANED_CSV      = INTERMEDIATE_DIR / "cleaned_stores.csv"
DOMAINS_CSV      = INTERMEDIATE_DIR / "stores_with_domains.csv"
ENRICHED_CSV     = INTERMEDIATE_DIR / "enriched_stores.csv"
MANUAL_REVIEW_CSV = OUTPUT_DIR / "needs_manual_review.csv"

# ─── Domain Verification Scoring ─────────────────────────────────────────────

DOMAIN_SCORE_HIGH   = 65   # auto-accept
DOMAIN_SCORE_MEDIUM = 30   # save to manual review
# below = reject → MARKETPLACE_ONLY

# Cap rule: a candidate cannot reach HIGH without at least one of these
# strong-match reasons. Prevents single-token coincidence matches from auto-accepting.
HIGH_REQUIRES_ONE_OF = {
    'SLUG_MATCH', 'NAME_EXACT_MATCH', 'FULLNAME_IN_TITLE', 'FULLNAME_IN_BODY',
}

# ALL_TOKENS bonus only awarded when there are >= 2 distinctive tokens
MIN_TOKENS_FOR_BONUS = 2

# CAPTCHA wait windows (seconds)
CAPTCHA_WAIT_PRIORITY = 420   # 7 minutes for slug/name-exact priority candidates
CAPTCHA_WAIT_NORMAL   = 90    # 90 seconds for non-priority candidates

GUN_CONTEXT_KEYWORDS = [
    'firearm', 'firearms', 'ffl', 'rifle', 'pistol', 'ammo',
    'ammunition', 'glock', 'colt', 'shotgun', 'gunsmith',
    'nra', 'cerakote', 'reloading', 'magazine', '2nd amendment',
    'second amendment', 'ar-15', 'ar15', 'handgun',
]

PARKED_DOMAIN_SIGNALS = [
    'domain for sale', 'buy this domain', 'parked at',
    'godaddy.com/domains', 'sedo.com', 'dan.com',
    'this domain is for sale', 'available for purchase',
    'domain may be for sale', 'hugedomains.com',
]

INTERMEDIATE_DIR.mkdir(exist_ok=True)
OUTPUT_DIR.mkdir(exist_ok=True)

# ─── Rate Limiting ───────────────────────────────────────────────────────────

MIN_DELAY = 0.1
MAX_DELAY = 0.5
