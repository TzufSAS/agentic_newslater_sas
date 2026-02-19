"""
LLM-based interest profile generator.

Takes the user's structured selections + free text and produces
a comprehensive interest profile prompt (similar to USER_INTEREST_PROFILE in config.py).
Falls back to a template-based profile if no LLM API key is available.
"""

import json
import logging
from typing import List

from config import OPENAI_API_KEY, OPENAI_MODEL
from analyzer.relevance import _has_valid_api_key

logger = logging.getLogger(__name__)


def generate_interest_profile(
    topics: List[str],
    products: List[str],
    freetext: str,
) -> str:
    """
    Generate a structured interest profile from user inputs.

    If an OpenAI API key is available, uses the LLM to create a rich,
    detailed profile. Otherwise, composes a template-based profile.
    """
    if _has_valid_api_key():
        return _generate_with_llm(topics, products, freetext)
    else:
        return _generate_template(topics, products, freetext)


def _generate_template(
    topics: List[str],
    products: List[str],
    freetext: str,
) -> str:
    """Build a profile from templates when no LLM is available."""
    lines = [
        "You are an analyst who identifies SAS content relevant to a user with the following interests:",
        "",
    ]
    if topics:
        lines.append(f"**Topics of interest:** {', '.join(topics)}")
    if products:
        lines.append(f"**SAS products of interest:** {', '.join(products)}")
    if freetext:
        lines.append(f"**Additional interests:** {freetext}")

    lines.extend([
        "",
        "Content that is NOT relevant:",
        "- Generic marketing fluff with no technical substance",
        "- HR announcements, job postings, or purely organizational news",
    ])

    return "\n".join(lines)


def _generate_with_llm(
    topics: List[str],
    products: List[str],
    freetext: str,
) -> str:
    """Use the LLM to generate a rich, structured interest profile."""
    from openai import OpenAI

    client = OpenAI(api_key=OPENAI_API_KEY)

    user_input = {
        "selected_topics": topics,
        "selected_products": products,
        "free_text_description": freetext,
    }

    prompt = f"""A user is registering for a SAS content digest service. Based on their input below, 
generate a comprehensive interest profile that will be used to score SAS blog posts and community articles 
for relevance.

User input:
{json.dumps(user_input, indent=2)}

Generate a detailed interest profile in the following format:
1. A role description (e.g., "You are an analyst who identifies SAS content relevant to...")
2. A numbered list of specific interest areas with clear descriptions and priority levels
3. A list of content types that are NOT relevant

The profile should be detailed enough to accurately score articles but concise enough to fit in a prompt.
Return ONLY the profile text, no additional commentary."""

    try:
        response = client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=[
                {
                    "role": "system",
                    "content": "You generate content interest profiles for filtering SAS technical content. Be specific and actionable.",
                },
                {"role": "user", "content": prompt},
            ],
            temperature=0.3,
            max_tokens=500,
        )
        profile = response.choices[0].message.content.strip()
        logger.info(f"Generated LLM interest profile ({len(profile)} chars)")
        return profile
    except Exception as e:
        logger.error(f"LLM profile generation failed: {e}")
        # Fall back to template
        return _generate_template(topics, products, freetext)
