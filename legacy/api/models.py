"""
Pydantic models for the API request/response payloads.
"""

from pydantic import BaseModel, EmailStr, field_validator
from typing import List, Optional


class SubscribeRequest(BaseModel):
    """Registration / subscription request from the landing page."""
    full_name: str
    email: str
    interest_topics: List[str] = []
    interest_products: List[str] = []
    interest_freetext: str = ""
    frequency: str = "daily"
    verification_token: Optional[str] = None

    @field_validator("email")
    @classmethod
    def validate_miac_email(cls, v: str) -> str:
        v = v.strip().lower()
        if not v.endswith("@miac.com"):
            raise ValueError("Only @miac.com email addresses are allowed")
        if "@" not in v or len(v) < 10:
            raise ValueError("Invalid email format")
        return v

    @field_validator("frequency")
    @classmethod
    def validate_frequency(cls, v: str) -> str:
        allowed = {"daily", "weekly", "monthly"}
        if v not in allowed:
            raise ValueError(f"Frequency must be one of: {', '.join(allowed)}")
        return v

    @field_validator("full_name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        v = v.strip()
        if len(v) < 2:
            raise ValueError("Full name must be at least 2 characters")
        return v


class SubscribeResponse(BaseModel):
    """Response after successful subscription."""
    success: bool
    message: str
    interest_summary: Optional[str] = None


class UnsubscribeRequest(BaseModel):
    """Unsubscribe request."""
    email: str


class SubscriptionStatusResponse(BaseModel):
    """Current subscription status for a user."""
    subscribed: bool
    verified: bool = False
    frequency: Optional[str] = None
    interest_topics: Optional[List[str]] = None
    interest_products: Optional[List[str]] = None
    interest_summary: Optional[str] = None


class UpdateSubscriptionRequest(BaseModel):
    """Request to update an existing subscription."""
    email: str
    interest_topics: List[str] = []
    interest_products: List[str] = []
    interest_freetext: str = ""
    frequency: str = "daily"

    @field_validator("frequency")
    @classmethod
    def validate_frequency(cls, v: str) -> str:
        allowed = {"daily", "weekly", "monthly"}
        if v not in allowed:
            raise ValueError(f"Frequency must be one of: {', '.join(allowed)}")
        return v


class VerifyResponse(BaseModel):
    """Response after email verification."""
    success: bool
    message: str
