"""Scheduled Brave source discovery and AI opportunity matching.

GitHub Actions serializes runs with its workflow concurrency group. Avoid
holding a PostgreSQL connection open across long external HTTP/AI operations:
Neon can close idle SSL connections before cleanup.
"""
from __future__ import annotations

import logging
import os

from app.scanner import run_scanner
from app.source_discovery import SourceDiscovery

logger = logging.getLogger("opportunity_radar.automation")


def archive_unselected(db, today):
    """Soft-archive only shared notices with no legacy or workspace pursuit."""
    from sqlalchemy import exists, select, update
    from app.models import Opportunity as O
    from app.beta_models import WorkspaceOpportunity as W

    touched = exists(select(W.id).where(W.opportunity_id == O.id))
    result = db.execute(update(O).where(
        O.workspace_id.is_(None), O.deadline.is_not(None), O.deadline < today,
        O.is_expired.is_(False), O.is_lead.is_(False), O.status == "New",
        O.user_notes.is_(None), O.assigned_to.is_(None), O.lead_status.is_(None),
        O.next_action.is_(None), O.lead_notes.is_(None), ~touched,
    ).values(is_expired=True).execution_options(synchronize_session=False))
    return result.rowcount


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    database_url = os.environ.get("DATABASE_URL", "")
    if not database_url.startswith(
        ("postgresql://", "postgres://", "postgresql+psycopg://")
    ):
        raise RuntimeError(
            "Scheduled discovery requires the shared PostgreSQL DATABASE_URL"
        )
    if not os.environ.get("BRAVE_API_KEY", "").strip():
        raise RuntimeError("BRAVE_API_KEY is required for source discovery")
    if not os.environ.get("GEMINI_API_KEY", "").strip():
        raise RuntimeError("GEMINI_API_KEY is required for AI evaluation")

    mode = os.environ.get("AUTOMATION_MODE", "scan").strip().lower()
    if mode not in {"all", "discover", "scan", "scheduled"}:
        raise ValueError("Invalid AUTOMATION_MODE")

    # The GitHub workflow decides when discovery is due. A "scheduled"
    # invocation is scanning-only; the distinct discovery cron uses "all".
    if mode in {"all", "discover"}:
        logger.info("Starting Brave source discovery for Rwanda")
        summary = SourceDiscovery(country="Rwanda").run()
        logger.info(
            "Discovery finished: new=%s accepted=%s queries=%s failures=%s",
            summary["added_sources"],
            summary["accepted_sources"],
            summary["queries_executed"],
            summary["failed_queries"],
        )
        if summary["queries_executed"] and (
            summary["failed_queries"] == summary["queries_executed"]
        ):
            raise RuntimeError("All Brave discovery queries failed")

    if mode in {"all", "scan", "scheduled"}:
        from app.database import SessionLocal
        from datetime import datetime
        from zoneinfo import ZoneInfo
        with SessionLocal() as db:
            count = archive_unselected(db, datetime.now(ZoneInfo("Africa/Kigali")).date())
            db.commit()
        logger.info("Expired unselected opportunities archived=%s", count)
        logger.info("Scanning saved sources and evaluating business matches")
        run_scanner()
        logger.info("Opportunity scanning and matching finished")


if __name__ == "__main__":
    main()
