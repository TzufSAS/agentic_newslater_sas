"""
FastAPI application — serves the frontend and API routes,
starts the APScheduler for periodic digest jobs.
"""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from apscheduler.schedulers.background import BackgroundScheduler

from api.routes import health, subscriptions
from scheduler.runner import run_full_cycle

logger = logging.getLogger(__name__)

# ──────────────────────────────────────────────────────────
# Scheduler setup
# ──────────────────────────────────────────────────────────
scheduler = BackgroundScheduler()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Start scheduler on startup, shut down on exit."""
    # Run daily at 06:00 UTC (08:00 Israel time)
    scheduler.add_job(
        run_full_cycle,
        "cron",
        hour=6,
        minute=0,
        id="daily_digest",
        replace_existing=True,
    )
    scheduler.start()
    logger.info("⏰ Scheduler started — daily digest at 06:00 UTC")
    yield
    scheduler.shutdown()
    logger.info("Scheduler shut down.")


# ──────────────────────────────────────────────────────────
# FastAPI app
# ──────────────────────────────────────────────────────────
app = FastAPI(
    title="SAS Content Agent",
    description="Internal tool for personalized SAS content digests",
    version="2.0.0",
    lifespan=lifespan,
)

# Include API routes
app.include_router(health.router)
app.include_router(subscriptions.router)

# Serve static frontend files
app.mount("/static/logos", StaticFiles(directory="logos"), name="logos")
app.mount("/static", StaticFiles(directory="frontend"), name="static")


@app.get("/")
async def serve_landing_page():
    """Serve the main registration page."""
    return FileResponse("frontend/index.html")


@app.get("/verify.html")
async def serve_verify_page():
    """Serve the email verification page."""
    return FileResponse("frontend/verify.html")


@app.get("/manage.html")
async def serve_manage_page():
    """Serve the subscription management page."""
    return FileResponse("frontend/manage.html")
