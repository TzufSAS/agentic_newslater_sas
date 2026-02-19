"""
Scheduled job runner for the multi-user SAS Content Agent.

Handles:
1. Scraping all SAS sources → caching in DB
2. Running LLM analysis per unique interest profile → caching results
3. Composing and sending personalized digests to users due for email
"""

import logging
from datetime import datetime, timedelta, date, timezone

from scrapers.blogs_scraper import scrape_blogs
from scrapers.communities_scraper import scrape_communities
from scrapers import Article
from db.client import (
    store_articles,
    get_articles_since,
    get_active_subscriptions,
    get_unique_interest_profiles,
    get_cached_analysis,
    store_analysis,
    get_relevant_articles_for_hash,
    log_digest,
    is_user_due_for_digest,
)
from analyzer.relevance import analyze_relevance_for_profile
from emailer.sender import send_digest_to_user

logger = logging.getLogger(__name__)


def run_scrape_cycle():
    """
    Step 1: Scrape all SAS content sources and cache in the database.
    This runs once, regardless of how many users are subscribed.
    """
    logger.info("=" * 60)
    logger.info(f"SCRAPE CYCLE — {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    logger.info("=" * 60)

    # Scrape blogs
    logger.info("📝 Scraping SAS Blogs...")
    blog_articles = scrape_blogs()
    logger.info(f"  → Found {len(blog_articles)} blog articles")

    # Scrape communities
    logger.info("💬 Scraping SAS Communities...")
    community_articles = scrape_communities()
    logger.info(f"  → Found {len(community_articles)} community articles")

    # Store in database
    all_articles = blog_articles + community_articles
    if all_articles:
        article_dicts = [
            {
                "url": a.url,
                "title": a.title,
                "author": a.author,
                "excerpt": a.excerpt,
                "source": a.source,
                "topics": a.topics,
                "published": (datetime.now() - timedelta(days=1)).date().isoformat(),
            }
            for a in all_articles
        ]
        inserted = store_articles(article_dicts)
        logger.info(f"📊 Stored {inserted} new articles in database (total scraped: {len(all_articles)})")
    else:
        logger.info("No new articles found.")

    return len(all_articles)


def run_analysis_and_send():
    """
    Step 2 & 3: Analyze articles per interest profile and send personalized digests.

    Optimization: articles are analyzed once per unique interest_hash,
    then reused across all users sharing that profile.
    """
    logger.info("=" * 60)
    logger.info(f"ANALYSIS & SEND — {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    logger.info("=" * 60)

    # Get articles from the last scrape (yesterday's content)
    since = (datetime.now() - timedelta(days=2)).date()
    db_articles = get_articles_since(since)

    if not db_articles:
        logger.info("No recent articles in database. Skipping analysis.")
        return

    logger.info(f"📊 {len(db_articles)} articles available for analysis")

    # Get unique interest profiles
    profiles = get_unique_interest_profiles()
    logger.info(f"👥 {len(profiles)} unique interest profiles to analyze")

    # Run LLM analysis per unique profile
    for interest_hash, interest_profile in profiles:
        # Check which articles still need analysis for this profile
        articles_to_analyze = []
        for db_art in db_articles:
            cached = get_cached_analysis(db_art["id"], interest_hash)
            if not cached:
                articles_to_analyze.append(db_art)

        if not articles_to_analyze:
            logger.info(f"  ✅ Profile {interest_hash[:8]}... — all articles already analyzed")
            continue

        logger.info(f"  🤖 Profile {interest_hash[:8]}... — analyzing {len(articles_to_analyze)} articles")

        # Convert DB dicts to Article objects for the analyzer
        article_objs = [
            Article(
                title=a["title"],
                url=a["url"],
                date=a.get("published", ""),
                author=a.get("author", ""),
                excerpt=a.get("excerpt", ""),
                source=a.get("source", ""),
                topics=a.get("topics", []),
            )
            for a in articles_to_analyze
        ]

        # Run analysis with this interest profile
        analyzed = analyze_relevance_for_profile(article_objs, interest_profile)

        # Store results in cache
        for article_obj, db_art in zip(analyzed, articles_to_analyze):
            store_analysis(
                article_id=db_art["id"],
                interest_hash=interest_hash,
                is_relevant=article_obj.is_relevant,
                relevance_score=article_obj.relevance_score,
                relevance_reason=article_obj.relevance_reason,
                llm_summary=article_obj.llm_summary,
            )

    # Now send digests to users who are due
    logger.info("\n📧 Sending personalized digests...")
    subscriptions = get_active_subscriptions()
    sent_count = 0

    for sub in subscriptions:
        user = sub.get("users", {})
        user_id = sub.get("user_id")
        frequency = sub.get("frequency", "daily")

        if not is_user_due_for_digest(user_id, frequency):
            logger.info(f"  ⏭️  {user.get('email')} — not due yet (frequency: {frequency})")
            continue

        # Get relevant articles for this user's interest hash
        interest_hash = sub.get("interest_hash")
        relevant = get_relevant_articles_for_hash(interest_hash, since)

        # Build article list for the emailer
        digest_articles = []
        for r in relevant:
            art = r.get("scraped_articles", {})
            if not art:
                continue
            a = Article(
                title=art.get("title", ""),
                url=art.get("url", ""),
                date=art.get("published", ""),
                author=art.get("author", ""),
                excerpt=art.get("excerpt", ""),
                source=art.get("source", ""),
                topics=art.get("topics", []),
            )
            a.is_relevant = True
            a.relevance_score = r.get("relevance_score", 0)
            a.relevance_reason = r.get("relevance_reason", "")
            a.llm_summary = r.get("llm_summary", "")
            digest_articles.append(a)

        digest_articles.sort(key=lambda x: x.relevance_score, reverse=True)

        # Send the email
        success = send_digest_to_user(
            articles=digest_articles,
            recipient_email=user.get("email", ""),
            recipient_name=user.get("full_name", ""),
        )

        if success:
            log_digest(user_id, len(digest_articles), "sent")
            sent_count += 1
            logger.info(f"  ✅ {user.get('email')} — {len(digest_articles)} articles sent")
        else:
            log_digest(user_id, len(digest_articles), "failed")
            logger.error(f"  ❌ {user.get('email')} — send failed")

    logger.info(f"\n🎉 Digest cycle complete. Sent {sent_count}/{len(subscriptions)} emails.")


def run_full_cycle():
    """Run the complete scrape → analyze → send pipeline."""
    try:
        run_scrape_cycle()
        run_analysis_and_send()
    except Exception as e:
        logger.error(f"Full cycle failed: {e}", exc_info=True)


def run_preview_for_user(email: str) -> dict:
    """
    Run an on-demand preview digest for a single user.

    Scrapes fresh content (or reuses recent articles), analyzes against
    the user's interest profile, and sends a personalized digest immediately.
    Bypasses the frequency/due check since this is an explicit user request.

    Returns dict with status info: { success, articles_sent, message }
    """
    from db.client import get_subscription_by_email, get_user_by_email

    logger.info(f"🔄 Preview digest requested for {email}")

    # Look up user + subscription
    user = get_user_by_email(email)
    if not user:
        return {"success": False, "articles_sent": 0, "message": "User not found"}

    sub = get_subscription_by_email(email)
    if not sub or not sub.get("is_active"):
        return {"success": False, "articles_sent": 0, "message": "No active subscription"}

    interest_profile = sub.get("interest_profile", "")
    if not interest_profile:
        return {"success": False, "articles_sent": 0, "message": "No interest profile configured"}

    # Step 1: Scrape (always fresh for preview)
    logger.info(f"  📝 Scraping content for preview...")
    blog_articles = scrape_blogs()
    community_articles = scrape_communities()
    all_articles = blog_articles + community_articles

    if not all_articles:
        logger.info(f"  No articles found. Sending 'no content' preview.")
        send_digest_to_user(
            articles=[],
            recipient_email=email,
            recipient_name=user.get("full_name", ""),
        )
        return {"success": True, "articles_sent": 0, "message": "No recent articles found — sent an empty digest as preview."}

    logger.info(f"  📊 {len(all_articles)} articles scraped, analyzing...")

    # Step 2: Analyze with user's profile
    analyzed = analyze_relevance_for_profile(all_articles, interest_profile)
    relevant = [a for a in analyzed if a.is_relevant]
    relevant.sort(key=lambda a: a.relevance_score, reverse=True)

    logger.info(f"  🎯 {len(relevant)} relevant articles out of {len(all_articles)}")

    # Step 3: Send
    success = send_digest_to_user(
        articles=relevant,
        recipient_email=email,
        recipient_name=user.get("full_name", ""),
    )

    if success:
        logger.info(f"  ✅ Preview digest sent to {email} ({len(relevant)} articles)")
        return {"success": True, "articles_sent": len(relevant), "message": f"Preview sent! {len(relevant)} relevant articles delivered to your inbox."}
    else:
        logger.error(f"  ❌ Preview digest failed for {email}")
        return {"success": False, "articles_sent": 0, "message": "Failed to send the preview email. Please try again."}

