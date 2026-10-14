"""
Send verification emails to new subscribers.
"""

import logging
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from config import (
    SMTP_SERVER,
    SMTP_PORT,
    EMAIL_USERNAME,
    EMAIL_PASSWORD,
    APP_BASE_URL,
)

logger = logging.getLogger(__name__)


def send_verification_email(email: str, full_name: str, token: str) -> bool:
    """Send a verification email with a clickable link."""
    verify_url = f"{APP_BASE_URL}/verify.html?token={token}"

    html = f"""\
<!DOCTYPE html>
<html>
<head>
    <style>
        body {{ font-family: 'Segoe UI', sans-serif; background: #f5f7fa; padding: 40px; }}
        .card {{ max-width: 520px; margin: 0 auto; background: white; border-radius: 12px;
                 box-shadow: 0 2px 12px rgba(0,0,0,0.08); padding: 40px; }}
        h1 {{ color: #1a1a2e; font-size: 22px; }}
        p {{ color: #444; line-height: 1.6; }}
        .btn {{ display: inline-block; padding: 14px 32px; background: linear-gradient(135deg, #0066cc, #0052a3);
                color: white; text-decoration: none; border-radius: 8px; font-weight: 600;
                margin: 20px 0; }}
        .footer {{ color: #888; font-size: 13px; margin-top: 30px; border-top: 1px solid #eee; padding-top: 15px; }}
    </style>
</head>
<body>
    <div class="card">
        <h1>👋 Welcome, {full_name}!</h1>
        <p>Thank you for subscribing to the <strong>SAS Content Digest</strong>.</p>
        <p>Please verify your email address to start receiving personalized digests:</p>
        <a href="{verify_url}" class="btn">✅ Verify My Email</a>
        <p class="footer">If you didn't request this, you can safely ignore this email.</p>
    </div>
</body>
</html>"""

    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = "🔍 Verify your SAS Content Digest subscription"
        msg["From"] = EMAIL_USERNAME
        msg["To"] = email
        msg.attach(MIMEText(html, "html"))

        with smtplib.SMTP(SMTP_SERVER, SMTP_PORT) as server:
            server.starttls()
            server.login(EMAIL_USERNAME, EMAIL_PASSWORD)
            server.sendmail(EMAIL_USERNAME, [email], msg.as_string())

        logger.info(f"Verification email sent to {email}")
        return True

    except Exception as e:
        logger.error(f"Failed to send verification email to {email}: {e}")
        return False
