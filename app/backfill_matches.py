"""Match existing verified shared notices after a company profile is created.

A new business can otherwise wait for every source to become scan-due again.
This bounded background worker is part of the existing scheduled scan; it
never changes source dates or the private pursuit state of any workspace.
"""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
import logging
import os

from sqlalchemy import or_, select

from app.database import SessionLocal
from app.intelligence.match_store import match_is_current
from app.intelligence.matching_engine import (
    CompanyMatchProcessingStatus,
    load_active_company_profiles,
    match_verified_opportunity,
)
from app.intelligence.opportunity_pipeline import (
    OpportunityProcessingStatus,
    load_canonical_analyses,
    opportunity_quality_status,
)
from app.intelligence.triage_engine import triage_verified_opportunity
from app.models import CompanyOpportunityMatch, Opportunity

log = logging.getLogger("opportunity_radar.backfill")


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    profiles = load_active_company_profiles(None)
    if not profiles:
        log.warning(
            "No active business profiles exist. Notices are saved, but "
            "qualified recommendations require a company profile."
        )
        return

    try:
        limit = max(1, min(25, int(os.getenv("MATCH_BACKFILL_LIMIT", "10"))))
    except ValueError:
        limit = 10

    stamp = datetime.now(timezone.utc)
    today = stamp.date()
    with SessionLocal() as db:
        opportunities = list(
            db.scalars(
                select(Opportunity)
                .where(
                    Opportunity.workspace_id.is_(None),
                    Opportunity.is_expired.is_(False),
                    or_(Opportunity.deadline.is_(None), Opportunity.deadline >= today),
                )
                .order_by(
                    Opportunity.deadline.asc().nulls_last(),
                    Opportunity.last_seen_at.desc(),
                )
                .limit(500)
            )
        )
        ids = {opportunity.id for opportunity in opportunities}
        analyses = load_canonical_analyses(db, ids)
        existing_matches = {
            (match.organization_id, match.opportunity_id): match
            for match in db.scalars(
                select(CompanyOpportunityMatch).where(
                    CompanyOpportunityMatch.opportunity_id.in_(ids)
                )
            )
        }

        todo = []
        for opportunity in opportunities:
            analysis = analyses.get(opportunity.id)
            if (
                analysis is None
                or opportunity_quality_status(analysis)
                is not OpportunityProcessingStatus.VERIFIED
            ):
                continue
            needed = []
            for profile in profiles:
                record = existing_matches.get((profile.company_id, opportunity.id))
                if record is not None and match_is_current(record, profile=profile, analysis=analysis):
                    continue
                if retry_due(record, stamp):
                    needed.append(profile)
            if needed:
                todo.append((opportunity.id, needed))

    log.info(
        "Backfill: %s active companies; %s current shared notices; "
        "%s verified notices needing matching; processing up to %s",
        len(profiles), len(opportunities), len(todo), limit,
    )
    _process_batch(todo, limit=limit, profiles=profiles)


def retry_due(record, stamp):
    """Transient failure backoff; a new or stale successful result is due now."""
    if record is None or not record.error_reason or not record.matched_at:
        return True
    last = record.matched_at
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return stamp - last >= timedelta(minutes=30)


def _process_batch(todo: list, *, limit: int, profiles) -> None:
    completed = 0
    matched = 0
    errors = 0
    attempted = 0
    consecutive = 0
    for item in todo[:limit]:
        # Integer input remains supported for existing callers and tests.
        opportunity_id, selected = item if isinstance(item, tuple) else (item, profiles)
        attempted += 1
        try:
            outcomes = match_verified_opportunity(
                opportunity_id, profiles=selected
            )
            matched += sum(item.qualifies_for_feed for item in outcomes)
            match_errors = sum(
                item.status is CompanyMatchProcessingStatus.ERROR
                for item in outcomes
            )
            errors += match_errors
            triage_verified_opportunity(
                opportunity_id, profiles=selected, matches=outcomes
            )
            if not match_errors:
                completed += 1
                consecutive = 0
            else:
                consecutive += 1
        except Exception:
            errors += 1
            consecutive += 1
            log.exception("Backfill failed for opportunity_id=%s", opportunity_id)
        if consecutive >= 2:
            log.warning("Matching paused after two consecutive unsuccessful opportunities; remaining work retained")
            break
    log.info(
        "Backfill complete: processed=%s qualifying_matches=%s errors=%s "
        "remaining=%s attempted=%s retry_needed=%s",
        completed, matched, errors, len(todo) - completed,
        attempted, attempted - completed,
    )


if __name__ == "__main__":
    main()
