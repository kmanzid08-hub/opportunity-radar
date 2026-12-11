"""Read-only quality review of retained public candidate evidence."""
from datetime import date, datetime, timezone
import logging
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import select
from app import candidate_queue as q
from app.models import AIOpportunityAnalysis
from app.intelligence.opportunity_analyzer import analyze_opportunity
from app.intelligence.opportunity_pipeline import (
    OpportunityProcessingStatus, opportunity_quality_status,
    build_opportunity_content_fingerprint,
)
from app.intelligence.schemas import OpportunityAnalysis, EligibilityStatus

log = logging.getLogger(__name__)


def missing_evidence(analysis):
    if analysis is None:
        return ["Original notice and structured analysis"]
    checks = (
        ("Issuing organization", analysis.issuing_organisation or analysis.buyer_name),
        ("Original issuer notice", analysis.original_source_url),
        ("Submission deadline", analysis.deadline),
        ("Scope or deliverables", analysis.scope or analysis.services_required or analysis.deliverables),
        ("Applicant eligibility", analysis.bidder_eligibility.status is not EligibilityStatus.UNSPECIFIED),
        ("Experience requirements", analysis.experience_requirements),
        ("Professional qualifications", analysis.qualification_requirements),
        ("Delivery geography", analysis.delivery_countries or analysis.geographic_scope.value in {"REMOTE", "GLOBAL"}),
        ("Submission instructions", analysis.submission_method or analysis.submission_address),
        ("Required documents", analysis.required_documents),
    )
    return [label for label, supplied in checks if not supplied]


def run_rejection_audit(limit=3):
    # No mutation of the original classification. Store an audit checkpoint
    # only after a completed second assessment and report disagreements.
    with q.SessionLocal() as db:
        candidates = list(db.scalars(select(q.CandidateQueue).where(
            q.CandidateQueue.state.in_(("DONE", "SCREENED"))
        ).order_by(q.CandidateQueue.priority.desc(), q.CandidateQueue.created_at.desc()).limit(500)))
        entries = []
        today = q.now().date()
        for candidate in candidates:
            if len(entries) >= limit:
                break
            marker = "quality-audit:" + candidate.key
            if db.get(q.ScanCheckpoint, marker) or db.get(q.ScanCheckpoint, "quality-miss:" + candidate.key):
                continue
            raw = q.unpack(candidate.payload)
            if raw.deadline and raw.deadline < today:
                continue
            original = db.scalar(select(AIOpportunityAnalysis).where(
                AIOpportunityAnalysis.source_url == raw.source_url,
                AIOpportunityAnalysis.workspace_id.is_(None),
            ))
            old = "SCREENED"
            if candidate.state != "SCREENED":
                if original is None or original.analysis_data is None:
                    continue
                if original.content_fingerprint != build_opportunity_content_fingerprint(raw, country_context=raw.country_context):
                    continue
                try:
                    old = opportunity_quality_status(OpportunityAnalysis.model_validate(original.analysis_data)).value
                except (ValueError, TypeError):
                    continue
                if old not in {"REJECTED", "REVIEW"}:
                    continue
            entries.append((marker, raw, old))
    completed = disagreement = failures = 0
    for marker, raw, old in entries:
        try:
            analysis = analyze_opportunity(
                source_url=raw.source_url, page_title=raw.title, page_content=raw.description or raw.title,
                source_name=raw.source_name, source_organisation=raw.organisation_name,
                outgoing_links=raw.outgoing_links, country_hint=raw.country_context,
            )
            new = opportunity_quality_status(analysis).value
            # Checkpoint records the audit was done; the original queue payload
            # and analysis remain unchanged. Public URL is available for review.
            with q.SessionLocal() as db:
                db.add(q.ScanCheckpoint(name=marker, completed_at=q.now()))
                if new == "VERIFIED":
                    db.add(q.ScanCheckpoint(name=marker.replace("quality-audit:", "quality-miss:", 1), completed_at=q.now()))
                db.commit()
            completed += 1
            if new == "VERIFIED":
                disagreement += 1
                parts = urlsplit(raw.source_url)
                safe_url = urlunsplit((parts.scheme, parts.hostname or "", parts.path, "", ""))
                log.warning("Rejection audit potential missed notice old=%s new=%s key=%s url=%s", old, new, marker, safe_url)
            else:
                log.info("Rejection audit old=%s new=%s key=%s", old, new, marker)
        except Exception as exc:
            failures += 1
            log.warning("Rejection audit deferred type=%s", type(exc).__name__)
    log.info("Rejection audit reviewed=%s potential_misses=%s unavailable=%s", completed, disagreement, failures)
    return completed, disagreement, failures


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    q.ensure_queue()
    run_rejection_audit(limit=3)
