"""
Cron entrypoint for running the full daily digest pipeline once.

Use this from Render Cron Job, for example:
python -m scheduler.run_daily
"""

import logging

from scheduler.runner import run_full_cycle
from config import LOG_LEVEL


def main() -> None:
    logging.basicConfig(
        level=getattr(logging, LOG_LEVEL.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    logger = logging.getLogger(__name__)
    logger.info("Starting scheduled digest cycle...")
    run_full_cycle()
    logger.info("Scheduled digest cycle finished.")


if __name__ == "__main__":
    main()
