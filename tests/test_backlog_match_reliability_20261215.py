"""Regression tests for queue backpressure and private match recovery."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app import candidate_queue as q
from app import queued_scanner as worker
from app import backfill_matches as backfill
from app import scanner
from app.intelligence import matching_engine as matching
from app.intelligence import free_api_fallback as fallback
from app.intelligence.match_store import match_is_current
from app.intelligence.notice_sections import NoticeSectionEvidence
from app.intelligence.schemas import CompanyMatch, OpportunityAnalysis
from app.models import CompanyOpportunityMatch
from app.schemas import RawOpportunity


def candidate(i):
    return RawOpportunity("Issuer", "Audit RFP", "Public source",
                          f"https://example.org/notice/{i}", "Invitation to submit proposals")


def test_discovery_limits_preserve_periodic_coverage():
    assert worker.discovery_allowance(0) == (24,16,3)
    assert worker.discovery_allowance(20) == (12,6,1)
    assert worker.discovery_allowance(56) == (0,0,0)
    assert worker.discovery_allowance(56,heartbeat_due=True) == (4,1,0)
    assert worker.discovery_allowance(56,forced=True) == (24,16,3)


def prepare_discovery(monkeypatch, heartbeat):
    monkeypatch.setenv("BACKLOG_DISCOVERY_CONTROL", "true")
    monkeypatch.setenv("HOURLY_SCAN_MODE", "true")
    monkeypatch.delenv("FORCE_JOB_BOARD_SCAN", raising=False)
    monkeypatch.delenv("FORCE_FULL_JOB_BOARD_SCAN", raising=False)
    monkeypatch.delenv("SOURCE_SCAN_RECOVERY_ONLY", raising=False)
    monkeypatch.setenv("DIRECT_TENDER_DISCOVERY", "true")
    monkeypatch.setattr(scanner, "approve_existing_sources", lambda: None)
    monkeypatch.setattr(scanner, "mark_expired_opportunities", lambda: None)
    monkeypatch.setattr(worker, "discovery_heartbeat_due", lambda: heartbeat)
    monkeypatch.setattr(q, "counts", lambda: {"PENDING": 56})
    monkeypatch.setattr(q, "job_board_due", lambda: False)


def test_high_backlog_postpones_discretionary_discovery(monkeypatch):
    prepare_discovery(monkeypatch, False)
    monkeypatch.setattr(worker, "CompanyWebsiteScanner",
                        lambda: pytest.fail("Unneeded publisher crawl"))
    assert worker.discover([]) == (0,0,0)


def test_daily_board_still_runs_under_pressure(monkeypatch):
    prepare_discovery(monkeypatch, False)
    monkeypatch.setattr(q,"job_board_due",lambda: True)
    saved, checkpoints = [], []
    monkeypatch.setattr(worker, "JobInRwandaScanner", lambda **kw: SimpleNamespace(
        iter_opportunities=lambda: iter([candidate(1), candidate(2)])))
    monkeypatch.setattr(q,"enqueue",lambda raw, profiles: saved.append(raw) or True)
    monkeypatch.setattr(q,"complete_job_board",lambda: checkpoints.append("complete"))
    assert worker.discover([]) == (2,2,0)
    assert len(saved) == 2 and checkpoints == ["complete"]


def test_heartbeat_saves_complete_source_even_over_target(monkeypatch):
    prepare_discovery(monkeypatch, True)
    saved, ack, marks = [], [], []
    batch=SimpleNamespace(crawl_succeeded=True,listings=[candidate(i) for i in range(7)])
    def batches(*,max_sources):
        assert max_sources == 1
        yield batch
    monkeypatch.setattr(worker,"CompanyWebsiteScanner",lambda:SimpleNamespace(
        iter_source_batches=batches, acknowledge_source=ack.append))
    monkeypatch.setattr(q,"enqueue",lambda raw,p: saved.append(raw) or True)
    monkeypatch.setattr(q,"record_checkpoint",marks.append)
    assert worker.discover([]) == (7,7,0)
    assert len(saved) == 7 and ack == [batch] and marks == ["backlog-discovery-heartbeat"]


def test_historical_match_survives_provider_failure_but_not_feed(monkeypatch):
    db_engine=create_engine("sqlite://")
    CompanyOpportunityMatch.__table__.create(db_engine)
    sessions=sessionmaker(bind=db_engine)
    monkeypatch.setattr(matching,"SessionLocal",sessions)
    profile=matching.CompanyProfileInput(1,{"services":["audit"]},70)
    notice=OpportunityAnalysis(decision="ACCEPT",confidence=95,reason="Tender",
                                opportunity_type="CONSULTANCY",status="ACTIVE")
    fingerprint=matching.build_match_fingerprint(company_profile=profile.profile,
                           opportunity=notice,minimum_score=70)
    match=CompanyMatch(company_id=1,score=91,match_strength="STRONG",
                       explanation="Technical fit",recommendation="Verify requirements")
    assert matching._persist_match(opportunity_id=1,profile=profile,
                                  fingerprint=fingerprint,match=match)
    assert not matching._persist_match(opportunity_id=1,profile=profile,
                        fingerprint="b"*64,match=None,error_reason="Provider unavailable")
    with sessions() as db:
        row=db.scalar(select(CompanyOpportunityMatch))
        assert row.score==91 and row.explanation=="Technical fit"
        assert row.match_fingerprint==fingerprint
        assert row.qualifies_for_feed is True  # historical, not current
        assert row.error_reason
        assert not match_is_current(row,profile=profile,analysis=notice)
    assert matching._cached_match(company_id=1,opportunity_id=1,fingerprint=fingerprint) is None


def test_primary_matching_not_interrupted_by_triage(monkeypatch):
    profile=matching.CompanyProfileInput(1,{"services":["audit"]},70)
    calls=[]
    def match(opportunity_id,profiles):
        calls.append(opportunity_id)
        return [matching.CompanyMatchOutcome(1,matching.CompanyMatchProcessingStatus.MATCHED,
                                             None,False)]
    monkeypatch.setattr(backfill,"match_verified_opportunity",match)
    monkeypatch.setattr(backfill,"triage_verified_opportunity",
                       lambda *a,**k: pytest.fail("Triage interrupted primary matches"))
    assert backfill._process_batch([(1,[profile]),(2,[profile])],limit=5,
                                  profiles=[profile],defer_triage=True)==(2,0)
    assert calls==[1,2]


def test_large_requests_route_to_nvidia_and_small_sections_to_groq(monkeypatch):
    groq=fallback.ProviderConfig(name="groq",model="test",base_url="https://example.org",
                                api_key="test",rpm=25,tpm=7000,rpd=900,tpd=180000)
    nvidia=fallback.ProviderConfig(name="nvidia",model="test",base_url="https://example.org",
                                  api_key="test",rpm=32,tpm=40000,rpd=3000,tpd=3000000)
    configs=[groq,nvidia]
    assert fallback._structured_route(configs,"x"*11000,"Extract",OpportunityAnalysis)==[nvidia,groq]
    assert fallback._structured_route(configs,"x"*1000,"Extract",NoticeSectionEvidence)==[groq,nvidia]
    assert fallback._structured_route([groq],"x"*11000,"Extract",OpportunityAnalysis)==[groq]


def test_backlog_worker_expands_without_discarding_deferrals(monkeypatch):
    db_engine=create_engine("sqlite://")
    q.CandidateQueue.__table__.create(db_engine)
    monkeypatch.setattr(q,"SessionLocal",sessionmaker(bind=db_engine))
    monkeypatch.setattr(q,"limit",lambda:24)
    monkeypatch.setenv("BACKLOG_DISCOVERY_CONTROL","true")
    monkeypatch.setenv("CANDIDATE_ADAPTIVE_BATCH","true")
    monkeypatch.delenv("BUSINESS_PRESCREEN",raising=False)
    monkeypatch.delenv("CANDIDATE_QUOTA_RECOVERY",raising=False)
    for i in range(40):
        q.enqueue(candidate(i))
    calls=[]
    def process(raw):
        calls.append(raw)
        return "retry" if len(calls) in (4,10,16,22) else "rejected"
    monkeypatch.setattr(worker,"process_one",process)
    result=worker.drain()
    assert result["attempted"]==24 and result["deferred"]==4
    assert q.counts()=={"PENDING":20,"DONE":20}
