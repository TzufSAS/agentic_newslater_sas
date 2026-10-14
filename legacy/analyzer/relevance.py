"""
LLM-based relevance analyzer for scraped SAS content.

Uses OpenAI GPT-4o-mini to classify articles by relevance
based on the user's interest profile defined in config.py.
Falls back to sending all content when no API key is configured.
"""

import json
import logging
from typing import List

from config import OPENAI_API_KEY, OPENAI_MODEL, USER_INTEREST_PROFILE
from scrapers import Article

logger = logging.getLogger(__name__)

# Common placeholder values that should be treated as "no key"
_PLACEHOLDER_KEYS = {
    "",
    "sk-your-api-key-here",
    "your-api-key-here",
    "CHANGE_ME",
}


def _has_valid_api_key() -> bool:
    """Check if a real (non-placeholder) OpenAI API key is configured."""
    return bool(OPENAI_API_KEY) and OPENAI_API_KEY.strip() not in _PLACEHOLDER_KEYS


def _build_articles_payload(articles: List[Article]) -> str:
    """Build a JSON payload of articles for the LLM to analyze."""
    payload = []
    for i, article in enumerate(articles):
        payload.append(
            {
                "id": i,
                "title": article.title,
                "excerpt": article.excerpt[:400] if article.excerpt else "",
                "topics": article.topics,
                "source": article.source,
                "url": article.url,
            }
        )
    return json.dumps(payload, indent=2)


def analyze_relevance(articles: List[Article]) -> List[Article]:
    """
    Analyze a list of articles using LLM and mark relevant ones.

    Each article gets:
    - is_relevant: True/False
    - relevance_score: 1-10
    - relevance_reason: Short explanation of why it's relevant
    - llm_summary: A concise 1-2 sentence summary of the content

    Returns the full list with relevance fields populated.
    Only articles with is_relevant=True should be included in the email.
    """
    if not articles:
        logger.info("No articles to analyze.")
        return articles

    if not _has_valid_api_key():
        logger.warning(
            "No valid OpenAI API key configured — falling back to sending ALL articles without LLM filtering."
        )
        for article in articles:
            article.is_relevant = True
            article.relevance_score = 5
            article.relevance_reason = "LLM analysis skipped (no API key)"
            article.llm_summary = article.excerpt[:200] if article.excerpt else ""
        return articles

    # Import OpenAI only when we actually need it
    from openai import OpenAI

    client = OpenAI(api_key=OPENAI_API_KEY)

    # Process in batches of 20 to stay within token limits
    batch_size = 20
    for batch_start in range(0, len(articles), batch_size):
        batch = articles[batch_start : batch_start + batch_size]
        articles_json = _build_articles_payload(batch)

        prompt = f"""{USER_INTEREST_PROFILE}

Below is a list of items scraped from SAS sources (blogs, communities, and YouTube videos). For each item, determine if it is relevant to the user based on the interest profile above.

Return a JSON array with one object per article. Each object must have:
- "id": the article ID from the input
- "relevant": true or false
- "score": relevance score 1-10 (10 = extremely relevant)
- "reason": 1 sentence explaining why it is or isn't relevant
- "summary": a concise 1-2 sentence summary of what the article is about (based on the title and excerpt)

Articles to analyze:
{articles_json}

Return ONLY the JSON array, no other text.
"""

        try:
            logger.info(
                f"  Sending batch of {len(batch)} articles to {OPENAI_MODEL}..."
            )
            response = client.chat.completions.create(
                model=OPENAI_MODEL,
                messages=[
                    {
                        "role": "system",
                        "content": "You are a content relevance classifier. Always respond with valid JSON only.",
                    },
                    {"role": "user", "content": prompt},
                ],
                temperature=0.1,
                response_format={"type": "json_object"},
            )

            result_text = response.choices[0].message.content
            logger.debug(f"  LLM response: {result_text}")

            # Parse JSON response
            result = json.loads(result_text)

            # Handle both {"articles": [...]} and [...] formats
            if isinstance(result, dict):
                # Find the array in the dict
                for key in result:
                    if isinstance(result[key], list):
                        result = result[key]
                        break

            if not isinstance(result, list):
                logger.warning("  LLM returned unexpected format. Marking batch as relevant.")
                for article in batch:
                    article.is_relevant = True
                    article.relevance_score = 5
                    article.relevance_reason = "LLM analysis format error"
                    article.llm_summary = article.excerpt[:200]
                continue

            # Map results back to articles
            result_map = {item["id"]: item for item in result if "id" in item}

            for i, article in enumerate(batch):
                analysis = result_map.get(i, {})
                article.is_relevant = analysis.get("relevant", False)
                article.relevance_score = analysis.get("score", 0)
                article.relevance_reason = analysis.get("reason", "")
                article.llm_summary = analysis.get(
                    "summary", article.excerpt[:200]
                )

        except json.JSONDecodeError as e:
            logger.error(f"  Failed to parse LLM JSON response: {e}")
            for article in batch:
                article.is_relevant = True
                article.relevance_score = 5
                article.relevance_reason = "LLM JSON parse error"
                article.llm_summary = article.excerpt[:200]
        except Exception as e:
            logger.error(f"  LLM analysis failed: {e}")
            for article in batch:
                article.is_relevant = True
                article.relevance_score = 5
                article.relevance_reason = f"LLM error: {str(e)[:50]}"
                article.llm_summary = article.excerpt[:200]

    relevant_count = sum(1 for a in articles if a.is_relevant)
    logger.info(
        f"LLM analysis complete. {relevant_count}/{len(articles)} articles marked as relevant."
    )

    return articles


def analyze_relevance_for_profile(articles: List[Article], interest_profile: str) -> List[Article]:
    """
    Analyze articles using a custom interest profile (for multi-user mode).
    Same logic as analyze_relevance but uses the provided profile instead of config.
    """
    if not articles:
        return articles

    if not _has_valid_api_key():
        for article in articles:
            article.is_relevant = True
            article.relevance_score = 5
            article.relevance_reason = "LLM analysis skipped (no API key)"
            article.llm_summary = article.excerpt[:200] if article.excerpt else ""
        return articles

    from openai import OpenAI

    client = OpenAI(api_key=OPENAI_API_KEY)

    batch_size = 20
    for batch_start in range(0, len(articles), batch_size):
        batch = articles[batch_start : batch_start + batch_size]
        articles_json = _build_articles_payload(batch)

        prompt = f"""{interest_profile}

Below is a list of items scraped from SAS sources (blogs, communities, and YouTube videos). For each item, determine if it is relevant to the user based on the interest profile above.

Return a JSON array with one object per article. Each object must have:
- "id": the article ID from the input
- "relevant": true or false
- "score": relevance score 1-10 (10 = extremely relevant)
- "reason": 1 sentence explaining why it is or isn't relevant
- "summary": a concise 1-2 sentence summary of what the article is about (based on the title and excerpt)

Articles to analyze:
{articles_json}

Return ONLY the JSON array, no other text.
"""

        try:
            logger.info(
                f"  Sending batch of {len(batch)} articles to {OPENAI_MODEL}..."
            )
            response = client.chat.completions.create(
                model=OPENAI_MODEL,
                messages=[
                    {
                        "role": "system",
                        "content": "You are a content relevance classifier. Always respond with valid JSON only.",
                    },
                    {"role": "user", "content": prompt},
                ],
                temperature=0.1,
                response_format={"type": "json_object"},
            )

            result_text = response.choices[0].message.content
            result = json.loads(result_text)

            if isinstance(result, dict):
                for key in result:
                    if isinstance(result[key], list):
                        result = result[key]
                        break

            if not isinstance(result, list):
                for article in batch:
                    article.is_relevant = True
                    article.relevance_score = 5
                    article.relevance_reason = "LLM analysis format error"
                    article.llm_summary = article.excerpt[:200]
                continue

            result_map = {item["id"]: item for item in result if "id" in item}
            for i, article in enumerate(batch):
                analysis = result_map.get(i, {})
                article.is_relevant = analysis.get("relevant", False)
                article.relevance_score = analysis.get("score", 0)
                article.relevance_reason = analysis.get("reason", "")
                article.llm_summary = analysis.get("summary", article.excerpt[:200])

        except Exception as e:
            logger.error(f"  LLM analysis failed: {e}")
            for article in batch:
                article.is_relevant = True
                article.relevance_score = 5
                article.relevance_reason = f"LLM error: {str(e)[:50]}"
                article.llm_summary = article.excerpt[:200]

    return articles


if __name__ == "__main__":
    # Test with sample articles
    logging.basicConfig(level=logging.INFO)
    sample = [
        Article(
            title="SAS Viya 4 Now Integrates with Azure OpenAI",
            url="https://blogs.sas.com/content/example1",
            date="February 17, 2026",
            author="John Doe",
            excerpt="SAS announces a new integration between SAS Viya 4 and Azure OpenAI services, enabling customers to leverage GPT models directly within SAS workflows.",
            source="SAS Blogs",
            topics=["Cloud", "AI"],
        ),
        Article(
            title="Tips for SAS 9.4 Macro Programming",
            url="https://blogs.sas.com/content/example2",
            date="February 17, 2026",
            author="Jane Smith",
            excerpt="Learn advanced macro programming techniques in SAS 9.4 to improve your code efficiency.",
            source="SAS Blogs",
            topics=["Programming Tips"],
        ),
    ]
    analyzed = analyze_relevance(sample)
    for a in analyzed:
        print(f"{'✅' if a.is_relevant else '❌'} [{a.relevance_score}] {a.title}")
        print(f"  Reason: {a.relevance_reason}")
        print()
