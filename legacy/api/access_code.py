"""
Manage-page access codes — short-lived 6-digit codes sent via email.
Codes expire after 60 seconds.
"""

import logging
import random
import smtplib
import time
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Optional

from config import SMTP_SERVER, SMTP_PORT, EMAIL_USERNAME, EMAIL_PASSWORD

logger = logging.getLogger(__name__)

# In-memory store: { email: (code, expiry_timestamp) }
_codes: dict[str, tuple[str, float]] = {}


def generate_code(email: str) -> str:
    """Generate a 6-digit code for the given email, valid for 60 seconds."""
    code = f"{random.randint(100000, 999999)}"
    _codes[email] = (code, time.time() + 60)
    return code


def verify_code(email: str, code: str) -> bool:
    """Verify a code for the given email. Returns True if valid and not expired."""
    entry = _codes.get(email)
    if not entry:
        return False
    stored_code, expiry = entry
    if time.time() > expiry:
        del _codes[email]
        return False
    if stored_code != code.strip():
        return False
    # Code is valid — consume it
    del _codes[email]
    return True


def send_access_code(email: str, full_name: str) -> bool:
    """Generate and send a 6-digit access code via email."""
    code = generate_code(email)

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
        .code {{ font-size: 36px; font-weight: 700; letter-spacing: 8px; color: #0066cc;
                  text-align: center; padding: 20px; background: #f0f7ff; border-radius: 8px;
                  margin: 20px 0; }}
        .footer {{ color: #888; font-size: 13px; margin-top: 30px; border-top: 1px solid #eee; padding-top: 15px; }}
    </style>
</head>
<body>
    <div class="card">
        <h1>🔐 Your Access Code</h1>
        <p>Hi {full_name or 'there'},</p>
        <p>Use this code to access your subscription settings:</p>
        <div class="code">{code}</div>
        <p>This code expires in <strong>60 seconds</strong>.</p>
        <p class="footer">If you didn't request this, you can safely ignore this email.</p>
    </div>
</body>
</html>"""

    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = "🔐 Your SAS Content Digest access code"
        msg["From"] = EMAIL_USERNAME
        msg["To"] = email
        msg.attach(MIMEText(html, "html"))

        with smtplib.SMTP(SMTP_SERVER, SMTP_PORT) as server:
            server.starttls()
            server.login(EMAIL_USERNAME, EMAIL_PASSWORD)
            server.sendmail(EMAIL_USERNAME, [email], msg.as_string())

        logger.info(f"Access code sent to {email}")
        return True

    except Exception as e:
        logger.error(f"Failed to send access code to {email}: {e}")
        return False


# HMAC Configuration
import hmac
import hashlib
import os

SECRET_KEY = os.getenv("SECRET_KEY", "dev-secret-key-change-me").encode()


def create_verification_token(email: str) -> str:
    """Create a signed token for a verified email."""
    # Token format: email:signature
    signature = hmac.new(SECRET_KEY, email.encode(), hashlib.sha256).hexdigest()
    return f"{email}:{signature}"


def validate_verification_token(token: str) -> Optional[str]:
    """
    Validate the token. Returns the email if valid, None otherwise.
    Matches the email against the signature using the secret key.
    """
    try:
        if not token or ":" not in token:
            return None
        
        email, signature = token.rsplit(":", 1)
        expected_signature = hmac.new(SECRET_KEY, email.encode(), hashlib.sha256).hexdigest()
        
        if hmac.compare_digest(signature, expected_signature):
            return email
        return None
    except Exception:
        return None


# ── Session tokens (time-limited, for skipping re-verification) ──

SESSION_TTL_SECONDS = 24 * 60 * 60  # 24 hours


def create_session_token(email: str) -> str:
    """Create a signed, time-limited session token for a verified user."""
    timestamp = str(int(time.time()))
    payload = f"{email}:{timestamp}"
    signature = hmac.new(SECRET_KEY, payload.encode(), hashlib.sha256).hexdigest()
    return f"{email}:{timestamp}:{signature}"


def validate_session_token(token: str) -> Optional[str]:
    """
    Validate a session token. Returns the email if valid and not expired,
    None otherwise.
    """
    try:
        if not token or token.count(":") < 2:
            return None

        # Split into email, timestamp, signature
        parts = token.rsplit(":", 2)
        if len(parts) != 3:
            return None

        email, timestamp_str, signature = parts
        payload = f"{email}:{timestamp_str}"
        expected_signature = hmac.new(SECRET_KEY, payload.encode(), hashlib.sha256).hexdigest()

        if not hmac.compare_digest(signature, expected_signature):
            return None

        # Check expiry
        created_at = int(timestamp_str)
        if time.time() - created_at > SESSION_TTL_SECONDS:
            return None

        return email
    except Exception:
        return None
