"""
Background loop that watches for stays whose check-out time has
passed and emails the consumption report for exactly that window.

Plain asyncio polling rather than a scheduler library — one query
every 60s is more than enough granularity for an end-of-stay report,
and it keeps the dependency list small.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

import db
import email_report

logger = logging.getLogger("water_flow.scheduler")

CHECK_INTERVAL_SECONDS = 60


async def run_stay_report_loop() -> None:
    while True:
        try:
            await process_due_stays()
        except Exception:
            logger.exception("Error while processing due stays")
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)


async def process_due_stays() -> None:
    now = datetime.now()
    for stay in db.due_stays(now):
        location = db.get_location_by_id(stay.location_id)
        location_name = location.name if location else f"location #{stay.location_id}"
        total_liters = db.sum_consumption(stay.location_id, stay.check_in, stay.check_out)

        try:
            await asyncio.to_thread(
                email_report.send_consumption_report,
                stay.recipient_email,
                location_name,
                stay.check_in,
                stay.check_out,
                total_liters,
            )
            db.mark_stay_sent(stay.id, total_liters)
            logger.info("Sent consumption report for stay %s (%.2f L)", stay.id, total_liters)
        except Exception as exc:
            db.mark_stay_failed(stay.id, str(exc))
            logger.exception("Failed to send report for stay %s", stay.id)
