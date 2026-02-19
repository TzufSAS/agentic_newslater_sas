#!/usr/bin/env python3
"""
SAS Content Scraping Agent — Main Orchestrator

Runs the full daily pipeline:
1. Scrape SAS Blogs (all topic pages)
2. Scrape SAS Communities Library
3. Analyze relevance via LLM (GPT-4o-mini)
4. Compose and send HTML digest email

Usage:
    python main.py              # Full pipeline
    python main.py --dry-run    # Scrape & analyze, but don't send email
    python main.py --scrape-only # Scrape only, skip LLM and email
"""

import argparse
import logging
import sys
from datetime import datetime, timedelta

from config import LOG_LEVEL
from scrapers.blogs_scraper import scrape_blogs
from scrapers.communities_scraper import scrape_communities
from analyzer.relevance import analyze_relevance, _has_valid_api_key
from emailer.sender import send_digest


def setup_logging():
    """Configure logging for the pipeline."""
    logging.basicConfig(
        level=getattr(logging, LOG_LEVEL, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def main():
    parser = argparse.ArgumentParser(description="SAS Content Scraping Agent")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Scrape and analyze, but don't send the email",
    )
    parser.add_argument(
        "--scrape-only",
        action="store_true",
        help="Scrape only, skip LLM analysis and email",
    )
    parser.add_argument(
        "--serve",
        action="store_true",
        help="Start the web server (FastAPI + scheduler)",
    )
    args = parser.parse_args()

    # Web server mode
    if args.serve:
        import uvicorn
        setup_logging()
        logging.getLogger("main").info("🚀 Starting SAS Content Agent web server...")
        uvicorn.run("api.app:app", host="0.0.0.0", port=8000, reload=False)
        return 0

    setup_logging()
    logger = logging.getLogger("main")

    yesterday = (datetime.now() - timedelta(days=1)).strftime("%B %d, %Y")
    logger.info("=" * 60)
    logger.info(f"SAS Content Scraping Agent — {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    logger.info(f"Looking for content published: {yesterday}")
    logger.info("=" * 60)

    # ──────────────────────────────────────────────────────────
    # Step 1: Scrape SAS Blogs
    # ──────────────────────────────────────────────────────────
    logger.info("\n📝 STEP 1: Scraping SAS Blogs...")
    blog_articles = scrape_blogs()
    logger.info(f"  → Found {len(blog_articles)} blog articles from yesterday")

    # ──────────────────────────────────────────────────────────
    # Step 2: Scrape SAS Communities
    # ──────────────────────────────────────────────────────────
    logger.info("\n💬 STEP 2: Scraping SAS Communities...")
    community_articles = scrape_communities()
    logger.info(f"  → Found {len(community_articles)} community articles from yesterday")

    # ──────────────────────────────────────────────────────────
    # Combine all articles
    # ──────────────────────────────────────────────────────────
    all_articles = blog_articles + community_articles
    logger.info(f"\n📊 Total articles scraped: {len(all_articles)}")

    if not all_articles:
        logger.info("No articles found from yesterday.")
        if not args.scrape_only and not args.dry_run:
            logger.info("Sending 'no content' notification email...")
            send_digest([])
        return 0

    if args.scrape_only:
        logger.info("\n--scrape-only mode. Printing results:")
        for i, a in enumerate(all_articles, 1):
            print(f"\n{i}. [{a.source}] {a.title}")
            print(f"   URL: {a.url}")
            print(f"   Date: {a.date} | Author: {a.author}")
            print(f"   Topics: {', '.join(a.topics)}")
            print(f"   Excerpt: {a.excerpt[:150]}...")
        return 0

    # ──────────────────────────────────────────────────────────
    # Step 3: LLM Relevance Analysis
    # ──────────────────────────────────────────────────────────
    llm_used = _has_valid_api_key()

    if llm_used:
        logger.info("\n🤖 STEP 3: Analyzing relevance with LLM...")
        all_articles = analyze_relevance(all_articles)

        relevant_articles = [a for a in all_articles if a.is_relevant]
        relevant_articles.sort(key=lambda a: a.relevance_score, reverse=True)

        logger.info(f"  → {len(relevant_articles)} articles marked as relevant")

        # Print analysis summary
        for a in all_articles:
            status = "✅" if a.is_relevant else "❌"
            logger.info(f"  {status} [{a.relevance_score:>2}/10] {a.title}")
            if a.relevance_reason:
                logger.info(f"      Reason: {a.relevance_reason}")
    else:
        logger.info("\n⚠️  STEP 3: No OpenAI API key — skipping LLM analysis.")
        logger.info("  All scraped articles will be included in the digest.")
        # Mark all articles for inclusion
        for a in all_articles:
            a.is_relevant = True
            a.relevance_score = 5
            a.relevance_reason = "LLM analysis skipped (no API key)"
            a.llm_summary = a.excerpt[:200] if a.excerpt else ""
        relevant_articles = all_articles

    if args.dry_run:
        logger.info("\n--dry-run mode. Email NOT sent.")
        if relevant_articles:
            logger.info(f"\nWould have sent {len(relevant_articles)} articles:")
            for a in relevant_articles:
                print(f"  • [{a.relevance_score}/10] {a.title}")
                print(f"    {a.llm_summary or a.excerpt[:150]}")
        return 0

    # ──────────────────────────────────────────────────────────
    # Step 4: Send Email Digest
    # ──────────────────────────────────────────────────────────
    logger.info("\n📧 STEP 4: Sending digest email...")
    success = send_digest(relevant_articles, llm_used=llm_used)

    if success:
        logger.info("\n🎉 Pipeline completed successfully!")
        return 0
    else:
        logger.error("\n⚠️ Pipeline completed but email sending failed.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
