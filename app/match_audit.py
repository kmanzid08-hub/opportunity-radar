"""Safe read-only diagnostics for current company-match records.

Never logs client descriptions, skills text, AI explanations, or tender contents.
Run after the scanner/backfill to learn why relevant notices miss the feed.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import logging
from sqlalchemy import or_, select

from app.database import SessionLocal
from app.intelligence.match_store import match_is_current
from app.intelligence.matching_engine import (
    CompanyMatchOutcome,
    CompanyMatchProcessingStatus,
    _match_from_record,
    load_active_company_profiles,
    match_exclusion_reasons,
    profile_evidence_counts,
)
from app.intelligence.opportunity_pipeline import (
    OpportunityProcessingStatus, load_canonical_analyses,
    opportunity_quality_status,
)
from app.models import CompanyOpportunityMatch, Opportunity

log = logging.getLogger("opportunity_radar.match_audit")


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    profiles = load_active_company_profiles(None)
    if not profiles:
        log.warning("Match audit: no active company profiles")
        return

    today = datetime.now(timezone.utc).date()
    with SessionLocal() as db:
        notices = list(db.scalars(
            select(Opportunity).where(
                Opportunity.workspace_id.is_(None),
                Opportunity.is_expired.is_(False),
                or_(Opportunity.deadline.is_(None), Opportunity.deadline >= today),
            ).order_by(
                Opportunity.last_seen_at.desc()
            ).limit(500)
        ))
        ids = {notice.id for notice in notices}
        analyses = load_canonical_analyses(db, ids)
        verified = {
            notice.id: analyses[notice.id]
            for notice in notices
            if notice.id in analyses
            and opportunity_quality_status(analyses[notice.id])
            is OpportunityProcessingStatus.VERIFIED
        }
        matches = list(db.scalars(select(CompanyOpportunityMatch).where(
            CompanyOpportunityMatch.opportunity_id.in_(set(verified))
        ))) if verified else []

    lookup = {(row.organization_id, row.opportunity_id): row for row in matches}
    log.info("Match audit verified_notices=%s active_companies=%s", len(verified), len(profiles))
    for profile in profiles:
        counts = Counter()
        top: list[tuple[int, int, str]] = []
        for opportunity_id, analysis in verified.items():
            record = lookup.get((profile.company_id, opportunity_id))
            if record is None:
                counts["missing_record"] += 1
                continue
            if not match_is_current(record, profile=profile, analysis=analysis):
                counts["stale_or_error_record"] += 1
                continue
            match = _match_from_record(record)
            if match is None:
                counts["invalid_record"] += 1
                continue
            outcome = CompanyMatchOutcome(
                company_id=profile.company_id,
                status=CompanyMatchProcessingStatus.CACHED,
                match=match,
                qualifies_for_feed=record.qualifies_for_feed,
            )
            reasons = match_exclusion_reasons(outcome, profile.minimum_score)
            for reason in reasons:
                counts[reason] += 1
            if not outcome.qualifies_for_feed:
                top.append((match.score, opportunity_id, ",".join(reasons)))
        evidence = profile_evidence_counts(profile)
        log.info(
            "Match audit company=%s verified=%s threshold=%s qualified=%s "
            "below_threshold=%s not_a_match=%s eligibility_conflict=%s "
            "missing=%s stale=%s invalid=%s "
            "profile_services=%s profile_capabilities=%s profile_expertise=%s "
            "profile_experience=%s",
            profile.company_id, len(verified), profile.minimum_score,
            counts["qualified"], counts["below_threshold"], counts["not_a_match"],
            counts["applicant_eligibility_conflict"], counts["missing_record"],
            counts["stale_or_error_record"], counts["invalid_record"],
            evidence["services"], evidence["capabilities"],
            evidence["expertise"], evidence["experience_entries"],
        )
        for score, opportunity_id, reason in sorted(top, reverse=True)[:8]:
            log.info(
                "Match audit near_candidate company=%s opportunity=%s "
                "score=%s threshold=%s reason=%s",
                profile.company_id, opportunity_id, score,
                profile.minimum_score, reason,
            )


if __name__ == "__main__":
    main()
