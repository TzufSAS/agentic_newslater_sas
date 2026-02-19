"""
Subscription routes — register, verify, unsubscribe, status.
"""

import logging
from fastapi import APIRouter, HTTPException

from api.models import (
    SubscribeRequest,
    SubscribeResponse,
    UnsubscribeRequest,
    SubscriptionStatusResponse,
    VerifyResponse,
)
from db.client import (
    create_user,
    get_user_by_email,
    verify_user,
    create_subscription,
    get_subscription_by_email,
    deactivate_subscription,
)
from api.interest_parser import generate_interest_profile
from api.verification_email import send_verification_email

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["subscriptions"])


@router.post("/subscribe", response_model=SubscribeResponse)
async def subscribe(req: SubscribeRequest):
    """
    Register a new user and create their subscription.
    Sends a verification email after LLM parses their interests.
    """
    try:
        # Check if user already exists
        existing_user = get_user_by_email(req.email)

        if existing_user:
            # Check if they already have an active subscription
            existing_sub = get_subscription_by_email(req.email)
            if existing_sub and existing_sub.get("is_active"):
                raise HTTPException(
                    status_code=409,
                    detail="This email already has an active subscription. Unsubscribe first to update."
                )
            user = existing_user
        else:
            # Create new user
            user = create_user(req.email, req.full_name)

        if not user or not user.get("id"):
            raise HTTPException(status_code=500, detail="Failed to create user")

        # Generate LLM interest profile from the user's input
        logger.info(f"Generating interest profile for {req.email}...")
        interest_profile = generate_interest_profile(
            topics=req.interest_topics,
            products=req.interest_products,
            freetext=req.interest_freetext,
        )

        # Create subscription
        sub = create_subscription(
            user_id=user["id"],
            interest_topics=req.interest_topics,
            interest_products=req.interest_products,
            interest_freetext=req.interest_freetext,
            interest_profile=interest_profile,
            frequency=req.frequency,
        )

        # Send verification email if user isn't already verified
        if not user.get("verified"):
            token = user.get("verify_token")
            if token:
                send_verification_email(req.email, req.full_name, token)

        logger.info(f"Subscription created for {req.email} (frequency: {req.frequency})")

        return SubscribeResponse(
            success=True,
            message=(
                "Subscription created! Please check your email to verify your address."
                if not user.get("verified")
                else "Subscription updated successfully!"
            ),
            interest_summary=interest_profile[:300],
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Subscription error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Registration failed: {str(e)}")


@router.get("/verify/{token}", response_model=VerifyResponse)
async def verify(token: str):
    """Verify a user's email address via their unique token."""
    user = verify_user(token)
    if not user:
        raise HTTPException(status_code=404, detail="Invalid or expired verification link")

    return VerifyResponse(
        success=True,
        message=f"Email verified successfully! Welcome, {user['full_name']}. You will start receiving digests soon.",
    )


@router.post("/unsubscribe")
async def unsubscribe(req: UnsubscribeRequest):
    """Deactivate a user's subscription."""
    email = req.email.strip().lower()
    success = deactivate_subscription(email)
    if not success:
        raise HTTPException(status_code=404, detail="No subscription found for this email")
    return {"success": True, "message": "Unsubscribed successfully."}


@router.get("/subscription/{email}", response_model=SubscriptionStatusResponse)
async def get_status(email: str):
    """Check subscription status for an email address."""
    sub = get_subscription_by_email(email.lower().strip())
    if not sub:
        return SubscriptionStatusResponse(subscribed=False)

    user = sub.get("user", {})
    return SubscriptionStatusResponse(
        subscribed=True,
        verified=user.get("verified", False),
        frequency=sub.get("frequency"),
        interest_topics=sub.get("interest_topics"),
        interest_products=sub.get("interest_products"),
        interest_summary=sub.get("interest_profile", "")[:300],
    )
