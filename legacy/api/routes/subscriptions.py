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
from api.access_code import (
    send_access_code,
    verify_code,
    create_verification_token,
    validate_verification_token,
    create_session_token,
    validate_session_token,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["subscriptions"])


@router.post("/subscribe")
async def subscribe(req: SubscribeRequest):
    """
    Register a new user and create their subscription.
    Sends a verification email after LLM parses their interests.
    REQUIRES email verification token from step 1.
    """
    try:
        # Validate verification token
        if not req.verification_token:
            raise HTTPException(status_code=400, detail="Missing verification token. Please verify your email first.")
        
        verified_email = validate_verification_token(req.verification_token)
        if not verified_email or verified_email != req.email.strip().lower():
             raise HTTPException(status_code=401, detail="Invalid verification token. Please verify your email again.")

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
            # Mark as verified immediately since they provided a valid token
            from db.client import verify_user
            # We need the user's verify_token to mark them as verified in DB?
            # actually verify_user takes a token. user['verify_token'] is the long UUID.
            # But here we used a short code + HMAC.
            # We should just update the user to verified=True directly in DB.
            # But the 'verify_user' function expects a token.
            # Let's peek at db.client.verify_user implementation?
            # Or we can just trust that 'create_subscription' or 'create_user' handles it?
            # create_user makes them unverified by default.
            # We should call a DB function to force-verify.
            # But wait, `verify_user` endpoint uses `verify_user(token)`.
            # We should probably expose a `mark_user_verified(email)` function in db/client.py
            # For now, let's just NOT send the email, and assume we will implement mark_verified.
            # ACTUALLY, simpler: just call verify_user with the user's stored token!
            token = user.get("verify_token")
            if token:
                verify_user(token)
                
        logger.info(f"Subscription created for {req.email} (frequency: {req.frequency})")

        # Generate session token so user can access manage page without re-verification
        session_token = create_session_token(req.email)

        return {
            "success": True,
            "message": "Subscription created and verified successfully!",
            "interest_summary": interest_profile[:500],
            "session_token": session_token,
        }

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

    # Code verified — return subscription data + session token
    sub = get_subscription_by_email(email)
    if not sub:
        raise HTTPException(status_code=404, detail="No active subscription found.")

    session_token = create_session_token(email)

    return {
        "success": True,
        "subscribed": True,
        "interest_topics": sub.get("interest_topics", []),
        "interest_products": sub.get("interest_products", []),
        "interest_freetext": sub.get("interest_freetext", ""),
        "frequency": sub.get("frequency", "daily"),
        "session_token": session_token,
    }


@router.post("/send-verification-code")
async def send_registration_code(req: UnsubscribeRequest):
    """Send a 6-digit verification code to any email (for registration)."""
    email = req.email.strip().lower()
    # We don't check if user exists, just send code.
    # Note: We reuse UnsubscribeRequest which just has 'email' field.
    
    # Send code
    # We pass 'there' as name since we might not know it yet, or we could accept name in req?
    # Req is UnsubscribeRequest (email only).
    success = send_access_code(email, "there")
    
    if not success:
         raise HTTPException(status_code=500, detail="Failed to send verification code.")

    return {"success": True, "message": "Verification code sent."}


@router.post("/verify-email-code")
async def verify_registration_code(req: dict):
    """
    Verify the 6-digit code during registration.
    Returns a signed token if valid.
    """
    email = req.get("email", "").strip().lower()
    code = req.get("code", "").strip()

    if not email or not code:
        raise HTTPException(status_code=400, detail="Email and code are required.")

    if not verify_code(email, code):
        raise HTTPException(status_code=401, detail="Invalid or expired code.")

    # Generate signed token
    token = create_verification_token(email)
    session_token = create_session_token(email)

    return {
        "success": True,
        "message": "Email verified.",
        "verification_token": token,
        "session_token": session_token,
    }


@router.post("/validate-session")
async def validate_session(req: dict):
    """
    Validate a session token and return subscription data.
    Used by the manage page to skip email re-verification.
    """
    token = req.get("session_token", "")
    if not token:
        raise HTTPException(status_code=400, detail="Missing session token.")

    email = validate_session_token(token)
    if not email:
        raise HTTPException(status_code=401, detail="Invalid or expired session.")

    sub = get_subscription_by_email(email)
    if not sub:
        raise HTTPException(status_code=404, detail="No active subscription found.")

    refreshed_session_token = create_session_token(email)

    return {
        "success": True,
        "subscribed": True,
        "email": email,
        "interest_topics": sub.get("interest_topics", []),
        "interest_products": sub.get("interest_products", []),
        "interest_freetext": sub.get("interest_freetext", ""),
        "frequency": sub.get("frequency", "daily"),
        "session_token": refreshed_session_token,
    }
