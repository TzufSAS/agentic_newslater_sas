"""
Supabase client wrapper — all database operations in one place.
"""

import hashlib
import logging
import uuid
from datetime import datetime, timedelta, date
from typing import Dict, List, Optional, Tuple

from supabase import create_client, Client

from config import SUPABASE_URL, SUPABASE_KEY

logger = logging.getLogger(__name__)

_client: Optional[Client] = None


def get_client() -> Client:
    """Get or create the Supabase client singleton."""
    global _client
    if _client is None:
        _client = create_client(SUPABASE_URL, SUPABASE_KEY)
    return _client


# ──────────────────────────────────────────────────────────
# Interest hashing
# ──────────────────────────────────────────────────────────

def compute_interest_hash(interest_profile: str) -> str:
    """SHA-256 hash of the LLM-generated interest profile for dedup."""
    return hashlib.sha256(interest_profile.strip().encode()).hexdigest()[:16]


# ──────────────────────────────────────────────────────────
# Users
# ──────────────────────────────────────────────────────────

def create_user(email: str, full_name: str) -> Dict:
    """Create a new user with a verification token. Returns the user dict."""
    client = get_client()
    token = uuid.uuid4().hex
    result = (
        client.table("users")
        .insert({
            "email": email.lower().strip(),
            "full_name": full_name.strip(),
            "verified": False,
            "verify_token": token,
        })
        .execute()
    )
    return result.data[0] if result.data else {}


def get_user_by_email(email: str) -> Optional[Dict]:
    """Find a user by email."""
    client = get_client()
    result = (
        client.table("users")
        .select("*")
        .eq("email", email.lower().strip())
        .execute()
    )
    return result.data[0] if result.data else None


def verify_user(token: str) -> Optional[Dict]:
    """Verify a user by their token. Returns the user dict or None."""
    client = get_client()
    result = (
        client.table("users")
        .select("*")
        .eq("verify_token", token)
        .execute()
    )
    if not result.data:
        return None
    user = result.data[0]
    client.table("users").update({"verified": True, "verify_token": None}).eq("id", user["id"]).execute()
    user["verified"] = True
    return user


# ──────────────────────────────────────────────────────────
# Subscriptions
# ──────────────────────────────────────────────────────────

def create_subscription(
    user_id: str,
    interest_topics: List[str],
    interest_products: List[str],
    interest_freetext: str,
    interest_profile: str,
    frequency: str = "daily",
) -> Dict:
    """Create or update a subscription for the user."""
    client = get_client()
    h = compute_interest_hash(interest_profile)

    # Deactivate any existing subscription for this user
    client.table("subscriptions").update({"is_active": False}).eq("user_id", user_id).execute()

    result = (
        client.table("subscriptions")
        .insert({
            "user_id": user_id,
            "interest_topics": interest_topics,
            "interest_products": interest_products,
            "interest_freetext": interest_freetext,
            "interest_profile": interest_profile,
            "interest_hash": h,
            "frequency": frequency,
            "is_active": True,
        })
        .execute()
    )
    return result.data[0] if result.data else {}


def get_active_subscriptions() -> List[Dict]:
    """Get all active, verified subscriptions (joined with user email)."""
    client = get_client()
    result = (
        client.table("subscriptions")
        .select("*, users(email, full_name, verified)")
        .eq("is_active", True)
        .execute()
    )
    # Filter to verified users only
    return [s for s in (result.data or []) if s.get("users", {}).get("verified", False)]


def get_subscription_by_email(email: str) -> Optional[Dict]:
    """Get the active subscription for an email address."""
    user = get_user_by_email(email)
    if not user:
        return None
    client = get_client()
    result = (
        client.table("subscriptions")
        .select("*")
        .eq("user_id", user["id"])
        .eq("is_active", True)
        .execute()
    )
    sub = result.data[0] if result.data else None
    if sub:
        sub["user"] = user
    return sub


def deactivate_subscription(email: str) -> bool:
    """Deactivate subscription for the given email. Returns True if found."""
    user = get_user_by_email(email)
    if not user:
        return False
    client = get_client()
    existing = (
        client.table("subscriptions")
        .select("id")
        .eq("user_id", user["id"])
        .eq("is_active", True)
        .execute()
    )
    if not existing.data:
        return False

    client.table("subscriptions").update({"is_active": False}).eq("user_id", user["id"]).eq("is_active", True).execute()
    return True


def get_unique_interest_profiles() -> List[Tuple[str, str]]:
    """Get deduplicated (interest_hash, interest_profile) pairs from active subs."""
    subs = get_active_subscriptions()
    seen = {}
    for s in subs:
        h = s.get("interest_hash")
        if h and h not in seen:
            seen[h] = s.get("interest_profile", "")
    return list(seen.items())


# ──────────────────────────────────────────────────────────
# Scraped Articles
# ──────────────────────────────────────────────────────────

def store_articles(articles: List[Dict]) -> int:
    """Store scraped articles, skipping duplicates. Returns count inserted."""
    client = get_client()
    inserted = 0
    for art in articles:
        try:
            client.table("scraped_articles").insert({
                "url": art["url"],
                "title": art["title"],
                "author": art.get("author", ""),
                "excerpt": art.get("excerpt", ""),
                "source": art.get("source", ""),
                "topics": art.get("topics", []),
                "published": art.get("published"),
            }).execute()
            inserted += 1
        except Exception:
            # Likely a duplicate (UNIQUE constraint)
            pass
    return inserted


def get_articles_since(since_date: date) -> List[Dict]:
    """Get articles published on or after the given date."""
    client = get_client()
    result = (
        client.table("scraped_articles")
        .select("*")
        .gte("published", since_date.isoformat())
        .order("published", desc=True)
        .execute()
    )
    return result.data or []


# ──────────────────────────────────────────────────────────
# Analysis Cache
# ──────────────────────────────────────────────────────────

def get_cached_analysis(article_id: str, interest_hash: str) -> Optional[Dict]:
    """Check if we already analyzed this article for this interest profile."""
    client = get_client()
    result = (
        client.table("analysis_cache")
        .select("*")
        .eq("article_id", article_id)
        .eq("interest_hash", interest_hash)
        .execute()
    )
    return result.data[0] if result.data else None


def store_analysis(
    article_id: str,
    interest_hash: str,
    is_relevant: bool,
    relevance_score: int,
    relevance_reason: str,
    llm_summary: str,
) -> Dict:
    """Store an LLM analysis result in the cache."""
    client = get_client()
    result = (
        client.table("analysis_cache")
        .upsert({
            "article_id": article_id,
            "interest_hash": interest_hash,
            "is_relevant": is_relevant,
            "relevance_score": relevance_score,
            "relevance_reason": relevance_reason,
            "llm_summary": llm_summary,
        })
        .execute()
    )
    return result.data[0] if result.data else {}


def get_relevant_articles_for_hash(interest_hash: str, since_date: date) -> List[Dict]:
    """Get relevant articles for a given interest hash, with article details."""
    client = get_client()
    result = (
        client.table("analysis_cache")
        .select("*, scraped_articles(*)")
        .eq("interest_hash", interest_hash)
        .eq("is_relevant", True)
        .gte("scraped_articles.published", since_date.isoformat())
        .order("relevance_score", desc=True)
        .execute()
    )
    return result.data or []


# ──────────────────────────────────────────────────────────
# Digest Log
# ──────────────────────────────────────────────────────────

def log_digest(user_id: str, article_count: int, status: str = "sent") -> Dict:
    """Log that a digest was sent to a user."""
    client = get_client()
    result = (
        client.table("digest_log")
        .insert({
            "user_id": user_id,
            "article_count": article_count,
            "status": status,
        })
        .execute()
    )
    return result.data[0] if result.data else {}


def get_last_digest(user_id: str) -> Optional[Dict]:
    """Get the most recent digest log entry for a user."""
    client = get_client()
    result = (
        client.table("digest_log")
        .select("*")
        .eq("user_id", user_id)
        .order("sent_at", desc=True)
        .limit(1)
        .execute()
    )
    return result.data[0] if result.data else None


def is_user_due_for_digest(user_id: str, frequency: str) -> bool:
    """Check if the user is due for a digest based on their frequency."""
    last = get_last_digest(user_id)
    if not last:
        return True  # Never sent before

    last_sent = datetime.fromisoformat(last["sent_at"].replace("Z", "+00:00"))
    now = datetime.now(last_sent.tzinfo)

    if frequency == "daily":
        return (now - last_sent) >= timedelta(hours=20)
    elif frequency == "weekly":
        return (now - last_sent) >= timedelta(days=6)
    elif frequency == "monthly":
        return (now - last_sent) >= timedelta(days=28)
    return True
