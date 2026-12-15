"""Regressions for evidence coverage, typed retries, and private matching."""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
import json

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app import candidate_queue as q, queued_scanner as worker, backfill_matches as backfill
from app.intelligence import free_api_fallback as f, notice_sections as sections
from app.intelligence import gemini_client as gc
from app.intelligence.gemini_diagnostics import GeminiDiagnostic
from app.intelligence.retry_policy import classify_retry, retry_minutes
from app.intelligence.schemas import OpportunityAnalysis, CompanyMatch
from app.intelligence.matching_engine import CompanyProfileInput
from app.intelligence.opportunity_pipeline import OpportunityProcessingStatus
from app.models import Opportunity, CompanyOpportunityMatch
from app.schemas import RawOpportunity
from app import local_match_shadow as local


def notice(**kwargs):
    data = dict(decision="ACCEPT", confidence=90, reason="Tender",
                opportunity_type="CONSULTANCY", status="ACTIVE",
                scope="Independent financial audit")
    return OpportunityAnalysis.model_validate(data | kwargs)


def test_preserve_more_than_twelve_unique_literal_quotes():
    unique = [f"Requirement clause {i:02d}." for i in range(20)]
    result = sections.NoticeSectionEvidence(quotes=unique + unique)
    assert result.quotes == unique
    assert sections.validated_quotes(" ".join(unique), result.quotes) == unique
    with pytest.raises(ValidationError):
        sections.NoticeSectionEvidence(quotes=[f"Requirement {i:02d}." for i in range(25)])
    with pytest.raises(ValueError, match="does not match"):
        sections.validated_quotes(" ".join(unique), result.quotes + ["Invented mandatory clause"])


def test_redundant_fragments_collapse_without_losing_unique_evidence():
    actual = ["Firms only.", "Firms only. Five years required.", "Deadline 15 December."]
    result = sections.NoticeSectionEvidence(quotes=actual*8)
    assert result.quotes == actual[1:]
    with pytest.raises(ValidationError):
        sections.NoticeSectionEvidence(quotes=["Valid"], extra="unknown")


def test_retry_policy_does_not_confuse_daily_and_minute_limits():
    assert retry_minutes("quota_minute", 1) == 5
    assert retry_minutes("quota_daily", 1) == 120
    assert retry_minutes("quota_daily", 5, progress=True) == 720
    assert retry_minutes("document_incomplete", 5, progress=True) == 10
    assert retry_minutes("document_oversize", 1, progress=True) == 360
    assert classify_retry(gc.GeminiResponseError("opaque",retry_reason="unsupported_quote")) == "unsupported_quote"
    assert classify_retry(gc.GeminiAPIError("opaque",diagnostic=GeminiDiagnostic("MODEL_UNAVAILABLE"))) == "provider_unavailable"
    assert classify_retry(gc.GeminiResponseError("secret error text")) == "classification_unavailable"


def test_community_exhaustion_reports_typed_reason(monkeypatch):
    cfg = f.ProviderConfig("nvidia","test","https://example.org","test",25,40000,100,100000)
    monkeypatch.setattr(f,"enabled_configs",lambda:[cfg])
    monkeypatch.setattr(f,"_attempt",lambda *args,**kw: (_ for _ in ()).throw(
        f.FreeAPIBudgetDeferred("quota", reason="shared_daily")))
    with pytest.raises(f.FreeAPIError) as result:
        f.generate_structured("Public notice",OpportunityAnalysis)
    assert result.value.retry_reason == "quota_daily"


def test_secondary_gemini_propagates_community_retry_reason(monkeypatch):
    monkeypatch.setattr(f, "any_enabled", lambda: True)
    monkeypatch.setattr(f,"generate_structured",lambda *a,**kw: (_ for _ in ()).throw(
        f.FreeAPIError("quota", retry_reason="quota_daily")))
    client=gc.GeminiClient(gc.GeminiConfig(api_key="test"))
    with f.secondary_work(), pytest.raises(gc.GeminiResponseError) as failure:
        client.generate_structured("Public notice",OpportunityAnalysis)
    assert failure.value.retry_reason == "quota_daily"


def test_same_provider_alternate_replaces_failed_matching_retry(monkeypatch):
    monkeypatch.setenv("GEMINI_MATCH_RETRY_MODEL","gemini-3.8-flash")
    monkeypatch.setattr(f,"any_enabled",lambda: True)
    monkeypatch.setattr(gc,"PROVIDER_CIRCUIT",gc.__dict__["PROVIDER_CIRCUIT"].__class__())
    monkeypatch.setattr(gc,"classify_gemini_error",
        lambda exc: GeminiDiagnostic("MODEL_UNAVAILABLE",503,True))
    monkeypatch.setattr("app.beta_security.reserve_ai_attempt",lambda:None)
    token=gc._matching_model_preference.set(None)
    calls=[]
    def generate_content(**kw):
        calls.append(kw["model"])
        if kw["model"]=="gemini-3.5-flash-lite":
            raise RuntimeError("unavailable")
        return SimpleNamespace(parsed=CompanyMatch(company_id=1,score=80,
            match_strength="STRONG",explanation="Fit",recommendation="Verify requirements"),
            usage_metadata=None)
    client=gc.GeminiClient(gc.GeminiConfig(api_key="test",model="gemini-3.5-flash-lite"),
        max_attempts=2,sleep=lambda _:None,
        client_factory=lambda **kw:SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)))
    try:
        assert client.generate_structured("Confidential matching input",CompanyMatch).score==80
        assert client.generate_structured("Another confidential match",CompanyMatch).score==80
    finally:
        gc._matching_model_preference.reset(token)
    assert calls==["gemini-3.5-flash-lite","gemini-3.8-flash","gemini-3.8-flash"]


def queue_db(monkeypatch):
    db_engine=create_engine("sqlite://")
    q.CandidateQueue.__table__.create(db_engine)
    q.ScanCheckpoint.__table__.create(db_engine)
    sessions=sessionmaker(bind=db_engine)
    monkeypatch.setattr(q,"SessionLocal",sessions)
    return sessions


def test_legacy_retry_migration_one_time_retains_attempts_and_typed_cooldowns(monkeypatch):
    sessions=queue_db(monkeypatch)
    stamp=datetime(2026,12,15,18,tzinfo=timezone.utc)
    monkeypatch.setattr(q,"now",lambda:stamp)
    for i in range(3):
        q.enqueue(RawOpportunity("Issuer","Audit RFP","Source",f"https://example.org/{i}","Tender"))
    with sessions() as db:
        rows=list(db.scalars(select(q.CandidateQueue).order_by(q.CandidateQueue.key)))
        for i,row in enumerate(rows):
            row.next_attempt_at=stamp+timedelta(hours=3)
            row.last_error="classification_unavailable" if i<2 else "quota_daily"
            row.attempts=4
        db.commit()
    assert q.recover_legacy_deferrals(limit=1)==1
    assert q.recover_legacy_deferrals(limit=15)==0
    assert q.pending_diagnostics()["ready"]==1
    with sessions() as db:
        rows=list(db.scalars(select(q.CandidateQueue)))
        assert all(row.attempts==4 for row in rows)
        assert sum(row.last_error=="quota_daily" for row in rows)==1


def test_document_specific_deferrals_do_not_trip_provider_breaker(monkeypatch):
    queue_db(monkeypatch)
    monkeypatch.delenv("CANDIDATE_QUOTA_PACING",raising=False)
    monkeypatch.delenv("CANDIDATE_QUOTA_RECOVERY",raising=False)
    monkeypatch.delenv("BUSINESS_PRESCREEN",raising=False)
    monkeypatch.setattr(q,"limit",lambda:6)
    for i in range(6):
        q.enqueue(RawOpportunity("Issuer","Audit RFP","Source",f"https://example.org/{i}","Tender"))
    calls=[]
    def process(raw):
        calls.append(raw)
        if len(calls)<4:
            worker._retry_reason.set("document_oversize")
            return "retry"
        return "rejected"
    monkeypatch.setattr(worker,"process_one",process)
    result=worker.drain()
    assert result["attempted"]==6 and result["deferred"]==3
    assert q.counts()=={"DONE":3,"PENDING":3}


def test_cooling_matches_prevent_optional_triage(monkeypatch):
    db_engine=create_engine("sqlite://")
    Opportunity.__table__.create(db_engine)
    CompanyOpportunityMatch.__table__.create(db_engine)
    sessions=sessionmaker(bind=db_engine)
    monkeypatch.setattr(backfill,"SessionLocal",sessions)
    profile=CompanyProfileInput(1,{"services":["audit"]},70)
    monkeypatch.setattr(backfill,"load_active_company_profiles",lambda _: [profile])
    monkeypatch.setattr(backfill,"load_canonical_analyses",lambda *args:{1:notice()})
    monkeypatch.setattr(backfill,"opportunity_quality_status",lambda _:OpportunityProcessingStatus.VERIFIED)
    stamp=datetime.now(timezone.utc)
    with sessions() as db:
        db.add(Opportunity(id=1,title="Audit",category="TENDER",source_name="Example",
            source_url="https://example.org/1",deadline=stamp.date()+timedelta(days=1),is_expired=False))
        db.add(CompanyOpportunityMatch(organization_id=1,opportunity_id=1,minimum_score=70,
            qualifies_for_feed=False,match_fingerprint="x",error_reason="provider unavailable",matched_at=stamp))
        db.commit()
    monkeypatch.setenv("MATCH_PRIMARY_FIRST","true")
    monkeypatch.setattr(backfill,"_process_batch",lambda todo,**kw:(0,0) if not todo else pytest.fail("Cooling record retried"))
    monkeypatch.setattr(backfill,"refresh_triage",lambda *args,**kw:pytest.fail("Matching backlog still outstanding"))
    backfill.main()


def test_local_shadow_similarity_is_not_a_qualification_score():
    calls=[]
    def embed(units):
        calls.extend(units)
        return [(1.0,0.0) if "audit" in text.lower() else (0.0,1.0) for text in units]
    profile={"name":"Company name","services":["Audit and assurance"],
             "preferred_sectors":["Unrelated desired sector"]}
    score,status=local.local_assessment(profile,notice(),embed)
    assert score==1.0 and status=="UNVERIFIED"
    assert "Company name" not in calls and "Unrelated desired sector" not in calls
    assert local.local_assessment({},notice(),embed)==(None,"INSUFFICIENT_EVIDENCE")
    assert local.comparison_auc([(0.9,"VERIFIED_POSITIVE"),(0.5,"VERIFIED_NEGATIVE"),(0.99,"NEEDS_VERIFICATION")])==1.0
