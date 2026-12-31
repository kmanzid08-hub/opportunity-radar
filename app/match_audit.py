"""Safe read-only diagnostics for current company-match records.

Never logs client descriptions, skills text, AI explanations, or tender contents.
Run after the scanner/backfill to learn why relevant notices miss the feed.
"""
from __future__ import annotations

from collections import Counter
from zoneinfo import ZoneInfo
from app.intelligence.eligibility import validate_match_eligibility, applicant_eligibility_state, individual_only_conflict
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

    today = datetime.now(ZoneInfo("Africa/Kigali")).date()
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
        titles = {n.id: " ".join((n.title or "").casefold().split()) for n in notices}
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

        # Existing positive records can disappear from the current feed for
        # reasons other than a lower fit score. Count those reasons separately.
        historical = list(db.execute(
            select(CompanyOpportunityMatch, Opportunity).join(
                Opportunity, Opportunity.id == CompanyOpportunityMatch.opportunity_id
            ).where(
                CompanyOpportunityMatch.organization_id.in_([p.company_id for p in profiles]),
                CompanyOpportunityMatch.qualifies_for_feed.is_(True),
                Opportunity.workspace_id.is_(None),
            ).limit(5000)
        ))
        visibility = {p.company_id: Counter() for p in profiles}
        profile_map = {p.company_id: p for p in profiles}
        for record, notice in historical:
            counts = visibility[record.organization_id]
            counts["stored_positive"] += 1
            if notice.is_expired or (notice.deadline is not None and notice.deadline < today):
                counts["expired_or_past_deadline"] += 1
            elif notice.id not in ids:
                counts["outside_audit_window"] += 1
            elif notice.id not in analyses:
                counts["no_current_analysis"] += 1
            elif notice.id not in verified:
                counts["not_verified"] += 1
            elif not match_is_current(record, profile=profile_map[record.organization_id], analysis=verified[notice.id]):
                counts["stale_or_error"] += 1
            elif _match_from_record(record) is None:
                counts["invalid_match"] += 1
            else:
                counts["current_positive"] += 1

    for company_id, counts in visibility.items():
        log.info("Match audit stored-positive visibility company=%s reasons=%s", company_id, dict(counts))

    lookup = {(row.organization_id, row.opportunity_id): row for row in matches}
    log.info("Match audit verified_notices=%s active_companies=%s", len(verified), len(profiles))
    for profile in profiles:
        counts = Counter()
        seen_titles = set()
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
            if outcome.qualifies_for_feed:
                try:
                    validate_match_eligibility(match, analysis)
                    if (match.company_id != profile.company_id
                            or match.applicant_eligibility != applicant_eligibility_state(analysis)
                            or individual_only_conflict(analysis)
                            or reasons != ("qualified",)):
                        counts["policy_flags"] += 1
                except (ValueError, TypeError):
                    counts["policy_flags"] += 1
                counts["checked"] += 1
                title = titles[opportunity_id]
                counts["repeat"] += int(bool(title) and title in seen_titles)
                counts["borderline"] += int(match.score < profile.minimum_score + 5)
                counts["strong"] += int(match.score >= 85)
                seen_titles.add(title)
            if not outcome.qualifies_for_feed:
                top.append((match.score, opportunity_id, ",".join(reasons)))
        log.info("Qualified distribution company=%s within_five=%s at_least_85=%s repeated_titles=%s",
                 profile.company_id, counts["borderline"], counts["strong"], counts["repeat"])
        log.info("Qualification recheck company=%s checked=%s policy_flags=%s",
                 profile.company_id, counts["checked"], counts["policy_flags"])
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
