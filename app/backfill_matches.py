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
    CompanyMatchProcessingStatus, CompanyMatchOutcome, _match_from_record,
    load_active_company_profiles,
    match_verified_opportunity,
)
from app.intelligence.opportunity_pipeline import (
    OpportunityProcessingStatus,
    load_canonical_analyses,
    opportunity_quality_status,
)
from app.intelligence.triage_engine import triage_verified_opportunity
from app.models import CompanyOpportunityMatch, CompanyOpportunityTriage, Opportunity
from app.intelligence.triage_store import stored_triage_result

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

        ranks = {}
        if os.getenv("MATCH_LOCAL_PRIORITY", "").lower() in {"1","true","yes","on"}:
            from app.local_match_shadow import current_rankings
            ranks = current_rankings(db, profiles, analyses)
        todo = []
        priority = {}
        cooling_pairs = 0
        outstanding_pairs = 0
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
                outstanding_pairs += 1
                if retry_due(record, stamp):
                    needed.append(profile)
                else:
                    cooling_pairs += 1
            if needed:
                # Revalidate previously positive matches and genuinely
                # missing matches before low-value repeated assessments.
                prior_positive = any(
                    getattr(existing_matches.get((p.company_id, opportunity.id)), "qualifies_for_feed", False)
                    for p in needed
                )
                missing = any((p.company_id, opportunity.id) not in existing_matches for p in needed)
                # Deadline-sensitive recovery remains first; local similarity
                # orders work only within the same urgency and history band.
                urgent = opportunity.deadline is not None and opportunity.deadline <= today + timedelta(days=2)
                rank = max((ranks.get((p.company_id, opportunity.id), -2.0) for p in needed),default=-2.0)
                priority[opportunity.id] = (not prior_positive, not missing, not urgent, -rank)
                todo.append((opportunity.id, needed))
        todo.sort(key=lambda item: priority[item[0]])

    log.info(
        "Backfill: %s active companies; %s current shared notices; "
        "%s verified notices needing matching; processing up to %s",
        len(profiles), len(opportunities), len(todo), limit,
    )
    log.info("Local provisional rankings available=%s; used for retry priority only",len(ranks))
    separated = os.getenv("MATCH_PRIMARY_FIRST", "").lower() in {"1", "true", "yes", "on"}
    completed, errors = _process_batch(todo, limit=limit, profiles=profiles, defer_triage=separated)
    if separated:
        if completed < len(todo) or errors or cooling_pairs:
            log.info("Triage refresh postponed: incomplete matching remaining=%s errors=%s cooling_pairs=%s outstanding_pairs_before=%s", len(todo) - completed, errors, cooling_pairs, outstanding_pairs)
        else:
            refresh_triage(profiles, limit=3)



def retry_due(record, stamp):
    """Transient failure backoff; a new or stale successful result is due now."""
    if record is None or not record.error_reason or not record.matched_at:
        return True
    last = record.matched_at
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return stamp - last >= timedelta(minutes=30)


def _process_batch(todo: list, *, limit: int, profiles, defer_triage=False) -> tuple[int, int]:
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
            if not defer_triage:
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
    return completed, errors


def refresh_triage(profiles, *, limit=3):
    """Refresh only current qualifying pairs, after primary matching is caught up.

    Triage is optional bid-readiness advice, not part of the qualification
    gate. Keep a separate bounded retry path even when no match needs repair.
    """
    stamp = datetime.now(timezone.utc)
    profile_map = {p.company_id: p for p in profiles}
    tasks = []
    with SessionLocal() as db:
        rows = list(db.execute(select(CompanyOpportunityMatch, Opportunity).join(
            Opportunity, Opportunity.id == CompanyOpportunityMatch.opportunity_id
        ).where(
            CompanyOpportunityMatch.organization_id.in_(profile_map),
            CompanyOpportunityMatch.qualifies_for_feed.is_(True),
            CompanyOpportunityMatch.error_reason.is_(None),
            Opportunity.workspace_id.is_(None),
            Opportunity.is_expired.is_(False),
            or_(Opportunity.deadline.is_(None), Opportunity.deadline >= stamp.date()),
        ).order_by(Opportunity.deadline.asc().nulls_last(), Opportunity.id.asc()).limit(500)))
        ids = {notice.id for _, notice in rows}
        analyses = load_canonical_analyses(db, ids)
        triage = {(r.organization_id, r.opportunity_id): r for r in db.scalars(
            select(CompanyOpportunityTriage).where(CompanyOpportunityTriage.opportunity_id.in_(ids))
        )}
        for record, notice in rows:
            profile = profile_map[record.organization_id]
            analysis = analyses.get(notice.id)
            if analysis is None or opportunity_quality_status(analysis) is not OpportunityProcessingStatus.VERIFIED:
                continue
            if not match_is_current(record, profile=profile, analysis=analysis):
                continue
            match = _match_from_record(record)
            if match is None:
                continue
            previous = triage.get((profile.company_id, notice.id))
            if stored_triage_result(notice, record, previous, profile=profile, analysis=analysis) is not None:
                continue
            if previous is not None and previous.error_reason and previous.assessed_at:
                last = previous.assessed_at
                if last.tzinfo is None:
                    last = last.replace(tzinfo=timezone.utc)
                if stamp - last < timedelta(hours=2):
                    continue
            tasks.append((notice.id, profile, CompanyMatchOutcome(
                profile.company_id, CompanyMatchProcessingStatus.CACHED, match, True)))
    errors = done = 0
    for opportunity_id, profile, match in tasks[:limit]:
        try:
            outcomes = triage_verified_opportunity(opportunity_id, profiles=[profile], matches=[match])
            if any(o.status == "ERROR" for o in outcomes):
                errors += 1
            else:
                done += 1
        except Exception:
            errors += 1
            log.exception("Triage retry failed opportunity=%s", opportunity_id)
        if errors >= 2:
            break
    log.info("Independent triage refresh completed=%s errors=%s due=%s", done, errors, len(tasks))


if __name__ == "__main__":
    main()
