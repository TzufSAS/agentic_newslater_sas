"""
Subscription routes — register, verify, unsubscribe, status.
"""

import logging
from fastapi import APIRouter, HTTPException

from api.models import (
    SubscribeRequest,
    SubscribeResponse,
    UnsubscribeRequest,
    UpdateSubscriptionRequest,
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
from api.access_code import send_access_code, verify_code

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
            interest_summary=interest_profile[:500],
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


@router.post("/preview-digest")
async def preview_digest(req: UnsubscribeRequest):
    """
    Send a preview digest to a user immediately.
    Runs scrape → analyze → send in a background thread.
    """
    import threading
    from scheduler.runner import run_preview_for_user

    email = req.email.strip().lower()

    # Quick validations before spawning background work
    user = get_user_by_email(email)
    if not user:
        raise HTTPException(status_code=404, detail="Email not found. Please register first.")

    sub = get_subscription_by_email(email)
    if not sub or not sub.get("is_active"):
        raise HTTPException(status_code=404, detail="No active subscription found.")

    # Run the heavy work in a background thread
    thread = threading.Thread(
        target=run_preview_for_user,
        args=(email,),
        daemon=True,
    )
    thread.start()

    logger.info(f"Preview digest triggered for {email} (background thread)")

    return {
        "success": True,
        "message": "Your preview digest is being prepared! It will arrive in your inbox within a couple of minutes.",
    }


@router.put("/subscription")
async def update_subscription(req: UpdateSubscriptionRequest):
    """
    Update an existing subscription's topics, products, and frequency.
    Regenerates the interest profile.
    """
    try:
        email = req.email.strip().lower()
        user = get_user_by_email(email)
        if not user:
            raise HTTPException(status_code=404, detail="Email not found.")

        existing_sub = get_subscription_by_email(email)
        if not existing_sub or not existing_sub.get("is_active"):
            raise HTTPException(status_code=404, detail="No active subscription found.")

        # Regenerate interest profile
        interest_profile = generate_interest_profile(
            topics=req.interest_topics,
            products=req.interest_products,
            freetext=req.interest_freetext,
        )

        # Create new subscription (deactivates old one)
        create_subscription(
            user_id=user["id"],
            interest_topics=req.interest_topics,
            interest_products=req.interest_products,
            interest_freetext=req.interest_freetext,
            interest_profile=interest_profile,
            frequency=req.frequency,
        )

        logger.info(f"Subscription updated for {email}")
        return {"success": True, "message": "Subscription updated successfully!"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Update error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Update failed: {str(e)}")


@router.post("/send-access-code")
async def send_manage_code(req: UnsubscribeRequest):
    """Send a 6-digit access code to the user's email for manage page access."""
    email = req.email.strip().lower()
    user = get_user_by_email(email)
    if not user:
        raise HTTPException(status_code=404, detail="No account found with this email.")

    sub = get_subscription_by_email(email)
    if not sub or not sub.get("is_active"):
        raise HTTPException(status_code=404, detail="No active subscription found.")

    success = send_access_code(email, user.get("full_name", ""))
    if not success:
        raise HTTPException(status_code=500, detail="Failed to send access code. Please try again.")

    return {"success": True, "message": "Access code sent to your email. It expires in 60 seconds."}


@router.post("/verify-access-code")
async def verify_manage_code(req: dict):
    """Verify the 6-digit access code and return subscription data."""
    email = req.get("email", "").strip().lower()
    code = req.get("code", "").strip()

    if not email or not code:
        raise HTTPException(status_code=400, detail="Email and code are required.")

    if not verify_code(email, code):
        raise HTTPException(status_code=401, detail="Invalid or expired code. Please request a new one.")

    # Code verified — return subscription data
    sub = get_subscription_by_email(email)
    if not sub:
        raise HTTPException(status_code=404, detail="No active subscription found.")

    return {
        "success": True,
        "subscribed": True,
        "interest_topics": sub.get("interest_topics", []),
        "interest_products": sub.get("interest_products", []),
        "interest_freetext": sub.get("interest_freetext", ""),
        "frequency": sub.get("frequency", "daily"),
    }

