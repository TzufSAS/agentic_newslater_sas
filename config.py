"""
Central configuration for the SAS Content Scraping Agent.
All topic URLs, user interest profile, and settings are defined here.
"""

import os
from dotenv import load_dotenv

load_dotenv()


def _as_bool(value: str, default: bool = False) -> bool:
    """Parse a boolean-ish env var string."""
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}

# ============================================================
# SAS Blogs Configuration
# ============================================================
# All topic categories from blogs.sas.com
BLOG_TOPICS = {
    "advanced-analytics": "Advanced Analytics",
    "analytics": "Analytics",
    "artificial-intelligence": "Artificial Intelligence",
    "cloud": "Cloud",
    "customer-intelligence": "Customer Intelligence",
    "data-for-good": "Data for Good",
    "data-management": "Data Management",
    "data-visualization": "Data Visualization",
    "featured": "Featured",
    "fraud-security": "Fraud & Security Intelligence",
    "innovation": "Innovation",
    "iot": "Internet of Things",
    "learn-sas": "Learn SAS",
    "machine-learning": "Machine Learning",
    "predictions": "Predictions",
    "programming-tips": "Programming Tips",
    "risk-management": "Risk Management",
    "sas-administrators": "SAS Administrators",
    "sas-events": "SAS Events",
    "students-educators": "Students & Educators",
}

BLOG_BASE_URL = "https://blogs.sas.com/content/topic/{topic}/"
BLOG_PAGE_URL = "https://blogs.sas.com/content/topic/{topic}/page/{page}/"

# ============================================================
# SAS Communities Configuration
# ============================================================
COMMUNITIES_BASE_URL = "https://communities.sas.com/t5/SAS-Communities-Library/tkb-p/library"
COMMUNITIES_PAGE_URL = "https://communities.sas.com/t5/SAS-Communities-Library/tkb-p/library/page/{page}"
COMMUNITIES_RSS_URL = "https://communities.sas.com/t5/SAS-Communities-Library/tkb-p/library/rss/board?board.id=library"

# ============================================================
# YouTube Configuration
# ============================================================
YOUTUBE_CHANNELS = [
    {
        "name": "SAS Software",
        "url": "https://www.youtube.com/@SASSoftware/videos",
        "source": "SAS YouTube (Official)",
    },
]

YOUTUBE_INFLUENCER_CHANNELS = [
    {
        "name": "SAS Users",
        "url": "https://www.youtube.com/@SASUsers/videos",
        "source": "SAS YouTube (Influencers)",
    },
    {
        "name": "David Weik",
        "url": "https://www.youtube.com/@DavidWeik/videos",
        "source": "SAS YouTube (Influencers)",
    },
]

# Max lookback window used during scraping to support weekly/monthly digests
YOUTUBE_LOOKBACK_DAYS = 30
YOUTUBE_MAX_ITEMS_PER_CHANNEL = 50

# ============================================================
# LLM / Relevance Configuration
# ============================================================
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL = "gpt-4o-mini"

# This prompt defines what content is relevant to the user.
# Adjust to change the filtering criteria.
USER_INTEREST_PROFILE = """
You are an analyst who identifies SAS content relevant to a SAS Viya platform administrator and data professional.

The user is interested in the following topics:
1. **Interesting use cases / case studies** — real-world examples of how organizations use SAS products.
2. **New release updates** — announcements about new versions, features, or capabilities in SAS products
   (especially SAS Viya 4, SAS Intelligent Decisioning, SAS Visual Analytics, SAS Model Manager).
3. **SAS Viya 4 integrations** — any integration between SAS Viya 4 and:
   - Cloud providers (Azure, AWS, GCP)
   - Open source tools and Python packages
   - Third-party applications
4. **AI Agents** — EVERYTHING related to AI agents, autonomous agents, agentic workflows,
   whether using SAS RAM (Remote Agent Manager) or any other framework. This is the HIGHEST priority topic.
5. **Machine Learning & Advanced Analytics** — new techniques, best practices, MLOps workflows in SAS.

Content that is NOT relevant:
- Generic marketing fluff with no technical substance
- Content focused solely on SAS 9.x (legacy) with no Viya relevance
- HR announcements, job postings, or purely organizational news
- Content about industries the user doesn't work in, unless it demonstrates a transferable technique
"""

# ============================================================
# Email Configuration
# ============================================================
SMTP_SERVER = os.getenv("SMTP_SERVER", "smtp.office365.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "") or "587")
EMAIL_USERNAME = os.getenv("EMAIL_USERNAME", "")
EMAIL_PASSWORD = os.getenv("EMAIL_PASSWORD", "")
EMAIL_RECIPIENTS = [
    r.strip() for r in os.getenv("EMAIL_RECIPIENTS", "").split(",") if r.strip()
]
EMAIL_SUBJECT_PREFIX = "🔍 SAS Daily Digest"

# ============================================================
# Supabase Configuration
# ============================================================
SUPABASE_URL = os.getenv("SUPABASE_URL", "")
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "")

# ============================================================
# App Configuration
# ============================================================
APP_BASE_URL = os.getenv("APP_BASE_URL", "http://localhost:8000")
RUN_SCHEDULER = _as_bool(os.getenv("RUN_SCHEDULER", "false"), default=False)

# ============================================================
# General Settings
# ============================================================
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
REQUEST_TIMEOUT = 30  # seconds
REQUEST_DELAY = 1.0   # seconds between requests (be polite)
MAX_PAGES_PER_TOPIC = 3  # max pages to scrape per blog topic
