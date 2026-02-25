"""
Email composer and sender for the SAS Daily Digest.

Composes a professional HTML email with article summaries and links,
and sends it via Microsoft 365 SMTP.
"""

import logging
import smtplib
from datetime import datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import List

from config import (
    EMAIL_PASSWORD,
    EMAIL_RECIPIENTS,
    EMAIL_SUBJECT_PREFIX,
    EMAIL_USERNAME,
    SMTP_PORT,
    SMTP_SERVER,
)
from scrapers import Article

logger = logging.getLogger(__name__)


def _compose_html(articles: List[Article], llm_used: bool = True) -> str:
    """
    Compose a professional HTML email body from relevant articles.
    Articles are grouped by source and sorted by relevance score.
    """
    yesterday = (datetime.now() - timedelta(days=1)).strftime("%B %d, %Y")

    # Group by source
    blog_articles = [a for a in articles if a.source == "SAS Blogs"]
    community_articles = [a for a in articles if a.source == "SAS Communities"]
    youtube_official = [a for a in articles if a.source == "SAS YouTube (Official)"]
    youtube_influencers = [a for a in articles if a.source == "SAS YouTube (Influencers)"]

    # Sort each group by relevance score (highest first)
    blog_articles.sort(key=lambda a: a.relevance_score, reverse=True)
    community_articles.sort(key=lambda a: a.relevance_score, reverse=True)
    youtube_official.sort(key=lambda a: a.relevance_score, reverse=True)
    youtube_influencers.sort(key=lambda a: a.relevance_score, reverse=True)

    html = f"""
<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
</head>
<body style="margin: 0; padding: 0; background-color: #f4f6f9; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif;">
    <table width="100%" cellpadding="0" cellspacing="0" style="background-color: #f4f6f9; padding: 20px 0;">
        <tr>
            <td align="center">
                <table width="640" cellpadding="0" cellspacing="0" style="background-color: #ffffff; border-radius: 12px; overflow: hidden; box-shadow: 0 2px 8px rgba(0,0,0,0.08);">
                    <!-- Header -->
                    <tr>
                        <td style="background: linear-gradient(135deg, #0078d4 0%, #005a9e 100%); padding: 30px 40px; text-align: center;">
                            <h1 style="color: #ffffff; margin: 0; font-size: 24px; font-weight: 600;">
                                🔍 SAS Daily Digest
                            </h1>
                            <p style="color: #cce4f7; margin: 8px 0 0 0; font-size: 14px;">
                                {yesterday} &middot; {len(articles)} relevant article{'s' if len(articles) != 1 else ''} found
                            </p>
                        </td>
                    </tr>

                    <!-- Content -->
                    <tr>
                        <td style="padding: 0 40px 30px 40px;">
"""

    def _render_section(section_articles: List[Article], section_title: str, icon: str) -> str:
        """Render a section of articles."""
        if not section_articles:
            return ""

        section_html = f"""
                            <!-- Section: {section_title} -->
                            <h2 style="color: #333; font-size: 18px; margin: 30px 0 16px 0; padding-bottom: 8px; border-bottom: 2px solid #0078d4;">
                                {icon} {section_title}
                                <span style="color: #999; font-weight: normal; font-size: 13px;">
                                    ({len(section_articles)} article{'s' if len(section_articles) != 1 else ''})
                                </span>
                            </h2>
"""
        for article in section_articles:
            # Relevance score badge color
            if article.relevance_score >= 8:
                badge_color = "#28a745"  # Green
                badge_bg = "#e6f4ea"
            elif article.relevance_score >= 5:
                badge_color = "#fd7e14"  # Orange
                badge_bg = "#fff3e0"
            else:
                badge_color = "#6c757d"  # Gray
                badge_bg = "#f5f5f5"

            # Topic tags
            tags_html = ""
            if article.topics:
                tags = article.topics[:4]  # Max 4 tags
                for tag in tags:
                    tags_html += f'<span style="display: inline-block; background: #e8f0fe; color: #1967d2; padding: 2px 8px; border-radius: 12px; font-size: 11px; margin-right: 4px; margin-bottom: 4px;">{tag}</span>'

            section_html += f"""
                            <div style="margin-bottom: 20px; padding: 16px; background: #fafbfc; border-radius: 8px; border-left: 4px solid {badge_color};">
                                <div style="display: flex; align-items: center; margin-bottom: 6px;">
                                    <span style="display: inline-block; background: {badge_bg}; color: {badge_color}; padding: 2px 8px; border-radius: 10px; font-size: 11px; font-weight: 600; margin-right: 8px;">
                                        Score: {article.relevance_score}/10
                                    </span>
                                    {tags_html}
                                </div>
                                <a href="{article.url}" style="color: #0078d4; text-decoration: none; font-size: 16px; font-weight: 600; line-height: 1.4;">
                                    {article.title}
                                </a>
                                <p style="color: #555; font-size: 13px; margin: 6px 0 4px 0; line-height: 1.5;">
                                    {article.llm_summary if article.llm_summary else article.excerpt[:200]}
                                </p>
                                <p style="color: #999; font-size: 12px; margin: 4px 0 0 0;">
                                    <em>{article.relevance_reason}</em>
                                </p>
                                <p style="color: #888; font-size: 11px; margin: 6px 0 0 0;">
                                    By {article.author if article.author else 'Unknown'} &middot; {article.date}
                                </p>
                            </div>
"""
        return section_html

    html += _render_section(blog_articles, "SAS Blogs", "📝")
    html += _render_section(community_articles, "SAS Communities", "💬")
    html += _render_section(youtube_official, "SAS YouTube (Official)", "🎥")
    html += _render_section(youtube_influencers, "SAS YouTube (Influencers)", "🎥")

    html += f"""
                        </td>
                    </tr>

                    <!-- Footer -->
                    <tr>
                        <td style="background: #f8f9fa; padding: 20px 40px; text-align: center; border-top: 1px solid #e9ecef;">
                            <p style="color: #999; font-size: 12px; margin: 0;">
                                Generated automatically by SAS Content Agent &middot; {datetime.now().strftime("%B %d, %Y at %H:%M")}
                            </p>
                            <p style="color: #bbb; font-size: 11px; margin: 6px 0 0 0;">
                                {"Powered by GPT-4o-mini relevance analysis" if llm_used else "LLM analysis not configured — showing all scraped articles"}
                            </p>
                        </td>
                    </tr>
                </table>
            </td>
        </tr>
    </table>
</body>
</html>
"""
    return html


def _compose_no_content_html() -> str:
    """Compose a short email when no relevant content was found."""
    yesterday = (datetime.now() - timedelta(days=1)).strftime("%B %d, %Y")

    return f"""
<!DOCTYPE html>
<html>
<head><meta charset="UTF-8"></head>
<body style="margin: 0; padding: 0; background-color: #f4f6f9; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif;">
    <table width="100%" cellpadding="0" cellspacing="0" style="background-color: #f4f6f9; padding: 20px 0;">
        <tr>
            <td align="center">
                <table width="640" cellpadding="0" cellspacing="0" style="background-color: #ffffff; border-radius: 12px; overflow: hidden; box-shadow: 0 2px 8px rgba(0,0,0,0.08);">
                    <tr>
                        <td style="background: linear-gradient(135deg, #6c757d 0%, #495057 100%); padding: 30px 40px; text-align: center;">
                            <h1 style="color: #ffffff; margin: 0; font-size: 24px;">📭 SAS Daily Digest</h1>
                            <p style="color: #dee2e6; margin: 8px 0 0 0; font-size: 14px;">{yesterday}</p>
                        </td>
                    </tr>
                    <tr>
                        <td style="padding: 40px; text-align: center;">
                            <p style="color: #666; font-size: 16px;">No relevant SAS content was published yesterday.</p>
                            <p style="color: #999; font-size: 13px;">The agent checked all blog topics and the communities library.</p>
                        </td>
                    </tr>
                </table>
            </td>
        </tr>
    </table>
</body>
</html>
"""


def send_digest(articles: List[Article], llm_used: bool = True) -> bool:
    """
    Compose and send the daily digest email.

    Args:
        articles: List of relevant articles (already filtered by LLM).

    Returns:
        True if email sent successfully, False otherwise.
    """
    if not EMAIL_USERNAME or not EMAIL_PASSWORD:
        logger.error("Email credentials not configured. Set EMAIL_USERNAME and EMAIL_PASSWORD in .env")
        return False

    if not EMAIL_RECIPIENTS:
        logger.error("No email recipients configured. Set EMAIL_RECIPIENTS in .env")
        return False

    yesterday = (datetime.now() - timedelta(days=1)).strftime("%B %d, %Y")

    # Compose the email
    msg = MIMEMultipart("alternative")
    msg["From"] = EMAIL_USERNAME
    msg["To"] = ", ".join(EMAIL_RECIPIENTS)

    if articles:
        msg["Subject"] = f"{EMAIL_SUBJECT_PREFIX} — {len(articles)} articles ({yesterday})"
        html_content = _compose_html(articles, llm_used=llm_used)
    else:
        msg["Subject"] = f"{EMAIL_SUBJECT_PREFIX} — No relevant content ({yesterday})"
        html_content = _compose_no_content_html()

    msg.attach(MIMEText(html_content, "html"))

    # Send
    try:
        logger.info(f"Connecting to {SMTP_SERVER}:{SMTP_PORT}...")
        with smtplib.SMTP(SMTP_SERVER, SMTP_PORT) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(EMAIL_USERNAME, EMAIL_PASSWORD)
            server.sendmail(EMAIL_USERNAME, EMAIL_RECIPIENTS, msg.as_string())

        logger.info(f"✅ Digest email sent to {', '.join(EMAIL_RECIPIENTS)}")
        return True

    except smtplib.SMTPAuthenticationError as e:
        logger.error(f"❌ SMTP authentication failed: {e}")
        return False
    except smtplib.SMTPException as e:
        logger.error(f"❌ SMTP error: {e}")
        return False
    except Exception as e:
        logger.error(f"❌ Failed to send email: {e}")
        return False

def send_digest_to_user(
    articles: List[Article],
    recipient_email: str,
    recipient_name: str = "",
    llm_used: bool = True,
) -> bool:
    """
    Send a personalized digest to a single user (multi-user mode).
    """
    if not EMAIL_USERNAME or not EMAIL_PASSWORD:
        logger.error("Email credentials not configured.")
        return False

    yesterday = (datetime.now() - timedelta(days=1)).strftime("%B %d, %Y")

    msg = MIMEMultipart("alternative")
    msg["From"] = EMAIL_USERNAME
    msg["To"] = recipient_email

    if articles:
        msg["Subject"] = f"{EMAIL_SUBJECT_PREFIX} — {len(articles)} articles ({yesterday})"
        html_content = _compose_html(articles, llm_used=llm_used)
    else:
        msg["Subject"] = f"{EMAIL_SUBJECT_PREFIX} — No relevant content ({yesterday})"
        html_content = _compose_no_content_html()

    msg.attach(MIMEText(html_content, "html"))

    try:
        with smtplib.SMTP(SMTP_SERVER, SMTP_PORT) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(EMAIL_USERNAME, EMAIL_PASSWORD)
            server.sendmail(EMAIL_USERNAME, [recipient_email], msg.as_string())

        logger.info(f"✅ Digest sent to {recipient_name} <{recipient_email}>")
        return True

    except Exception as e:
        logger.error(f"❌ Failed to send digest to {recipient_email}: {e}")
        return False


if __name__ == "__main__":
    # Test email composition (saves HTML to file for preview)
    logging.basicConfig(level=logging.INFO)
    sample = [
        Article(
            title="SAS Viya 4 Now Supports AI Agent Workflows",
            url="https://blogs.sas.com/content/example1",
            date="February 17, 2026",
            author="John Doe",
            excerpt="A deep dive into how SAS Viya's new agent framework enables autonomous ML workflows.",
            source="SAS Blogs",
            topics=["AI", "SAS Viya"],
            is_relevant=True,
            relevance_score=9,
            relevance_reason="Directly relevant: AI agents + SAS Viya integration",
            llm_summary="SAS Viya 4 introduces a new agent framework allowing users to build autonomous ML pipelines.",
        ),
    ]
    html = _compose_html(sample)
    with open("/tmp/digest_preview.html", "w") as f:
        f.write(html)
    print("Preview saved to /tmp/digest_preview.html")
