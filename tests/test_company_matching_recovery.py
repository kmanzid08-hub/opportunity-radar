from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app import backfill_matches as backfill
from app.intelligence import matching_engine as engine
from app.intelligence.schemas import (
    OpportunityAnalysis, BidderEligibility, EvidenceStatus, MatchStrength,
)


def test_retry_cooldown():
    stamp = datetime.now(timezone.utc)
    assert backfill.retry_due(None, stamp)
    record = SimpleNamespace(error_reason="provider unavailable", matched_at=stamp)
    assert not backfill.retry_due(record, stamp + timedelta(minutes=29))
    assert backfill.retry_due(record, stamp + timedelta(minutes=30))
    record.error_reason = None
    assert backfill.retry_due(record, stamp)


def test_backfill_pauses_and_retries_only_selected_pairs(monkeypatch):
    seen = []
    def fail(opportunity_id, *, profiles):
        seen.append((opportunity_id, profiles))
        return [engine.CompanyMatchOutcome(
            company_id=profiles[0].company_id,
            status=engine.CompanyMatchProcessingStatus.ERROR,
            match=None, qualifies_for_feed=False,
        )]
    monkeypatch.setattr(backfill, "match_verified_opportunity", fail)
    monkeypatch.setattr(backfill, "triage_verified_opportunity", lambda *a, **k: [])
    profile = engine.CompanyProfileInput(1, {"services": ["audit"]}, 70)
    other = engine.CompanyProfileInput(2, {"services": ["consulting"]}, 70)
    backfill._process_batch([(1, [profile]), (2, [other]), (3, [profile])], limit=10, profiles=[profile, other])
    assert seen == [(1, [profile]), (2, [other])]


def test_explicit_individual_only_conflict_requires_no_ai(monkeypatch):
    from app.intelligence.eligibility import individual_only_conflict
    analysis = OpportunityAnalysis(
        decision="ACCEPT", confidence=95, reason="Tender",
        opportunity_type="CONSULTANCY", status="ACTIVE",
        bidder_eligibility=BidderEligibility.model_construct(
            status=__import__("app.intelligence.schemas", fromlist=["EligibilityStatus"]).EligibilityStatus.RESTRICTED,
            allowed_applicant_types=[__import__("app.intelligence.schemas", fromlist=["ApplicantType"]).ApplicantType.INDIVIDUAL],
            evidence=["Only individual consultants may apply."],
        ),
    )
    assert individual_only_conflict(analysis)
    monkeypatch.setattr(engine, "_load_verified_analysis", lambda _: analysis)
    monkeypatch.setattr(engine, "_cached_match", lambda **kwargs: None)
    monkeypatch.setattr(engine, "_persist_match", lambda **kwargs: False)
    def prohibited(**kwargs):
        raise AssertionError("No provider request for explicit individual-only restriction")
    outcome = engine.match_verified_opportunity(
        1, profiles=[engine.CompanyProfileInput(1, {"services": ["audit"]}, 70)],
        matcher=prohibited,
    )[0]
    assert outcome.status is engine.CompanyMatchProcessingStatus.MATCHED
    assert outcome.match.match_strength is MatchStrength.NOT_A_MATCH
    assert outcome.match.applicant_eligibility is EvidenceStatus.CONFLICT
    assert not outcome.qualifies_for_feed
