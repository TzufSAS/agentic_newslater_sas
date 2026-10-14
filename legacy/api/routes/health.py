"""
Health check route for monitoring and Render deployment.
"""

from fastapi import APIRouter

router = APIRouter(tags=["health"])


@router.get("/api/health")
async def health_check():
    """Simple health check endpoint."""
    return {"status": "ok", "service": "SAS Content Agent"}
