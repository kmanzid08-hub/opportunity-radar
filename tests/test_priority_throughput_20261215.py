"""Focused production regressions: priority budgets, progress, and backoff."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import candidate_queue as q
from app import queued_scanner as worker
from app import quality_recovery as recovery
from app.beta_models import BetaUsage
from app.intelligence import free_api_fallback as fallback, notice_sections
from app.intelligence.claim_normalization import normalize_opportunity_claims
from app.intelligence.gemini_client import GeminiClient, GeminiConfig, GeminiResponseError
from app.intelligence.schemas import OpportunityAnalysis
from app.schemas import RawOpportunity


def result_data():
    return dict(decision="REVIEW", confidence=50, reason="Insufficient evidence",
                opportunity_type="UNKNOWN", status="UNKNOWN")


def test_secondary_budget_cannot_consume_primary_allowance(monkeypatch):
    engine = create_engine("sqlite://")
    BetaUsage.__table__.create(engine)
    import app.database as database
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setenv("AI_SHARED_PROVIDER_BUDGETS", "true")
    monkeypatch.delenv("AI_SECONDARY_BUDGET", raising=False)
    config = fallback.ProviderConfig(name="nvidia", model="test", api_key="test",
        base_url="https://example.org", rpm=20, tpm=20000, rpd=40, tpd=40000)
    with fallback.secondary_work():
        assert fallback._reserve_shared_budget(config, 9000)
        assert not fallback._reserve_shared_budget(config, 2000)
    assert not fallback.secondary_work_enabled()
    assert fallback._reserve_shared_budget(config, 9000)
    assert not fallback._reserve_shared_budget(config, 3000)  # minute cap


def test_secondary_exhaustion_does_not_spend_gemini_or_openai(monkeypatch):
    monkeypatch.setattr(fallback, "any_enabled", lambda: True)
    def exhausted(*a, **kw):
        raise fallback.FreeAPIError("quota")
    monkeypatch.setattr(fallback, "generate_structured", exhausted)
    client = GeminiClient(GeminiConfig(api_key="test"))
    monkeypatch.setattr(client, "_generate", lambda *a, **kw: pytest.fail("Secondary work used Gemini"))
    with fallback.secondary_work(), pytest.raises(GeminiResponseError, match="Secondary public work deferred"):
        client.generate_structured("public notice", OpportunityAnalysis)


def test_nvidia_contract_is_smaller_and_covers_all_fields():
    contract = fallback._instance_contract(OpportunityAnalysis)
    original = json.dumps(fallback._compact_schema(OpportunityAnalysis), separators=(",", ":"))
    assert len(contract) < len(original)
    assert "$defs" not in contract and "properties" not in contract
    for name in OpportunityAnalysis.model_fields:
        assert name in contract
    assert "CONSULTING_FIRM" in contract and "INDIVIDUAL" in contract
    assert "confidence (required): integer 0..100" in contract


def test_observed_nested_country_is_relocated_without_invention():
    data = result_data() | {"bidder_eligibility": {"eligibility_countries": ["Rwanda"]}}
    result = OpportunityAnalysis.model_validate(normalize_opportunity_claims(data, "OpportunityAnalysis"))
    assert result.eligibility_countries == ["Rwanda"]
    assert result.delivery_countries == []
    assert result.bidder_eligibility.status.value == "UNSPECIFIED"
    data["eligibility_countries"] = ["Kenya"]
    with pytest.raises(ValidationError):
        OpportunityAnalysis.model_validate(normalize_opportunity_claims(data, "OpportunityAnalysis"))


def test_progressive_review_cooldown_persists(monkeypatch):
    engine = create_engine("sqlite://")
    q.ScanCheckpoint.__table__.create(engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(q, "SessionLocal", sessions)
    stamp = [datetime(2026,12,15,10,tzinfo=timezone.utc)]
    monkeypatch.setattr(q, "now", lambda: stamp[0])
    key = "a"*64
    recovery.record_recovery_failure(key, "review")
    with sessions() as db:
        assert not recovery.recovery_due(db, key, stamp[0]+timedelta(hours=11))
        assert recovery.recovery_due(db, key, stamp[0]+timedelta(hours=12))
    stamp[0] += timedelta(hours=12)
    recovery.record_recovery_failure(key, "review")
    with sessions() as db:
        assert not recovery.recovery_due(db, key, stamp[0]+timedelta(hours=23))
        assert recovery.recovery_due(db, key, stamp[0]+timedelta(hours=24))


def test_progress_shortens_retry_and_does_not_trip_outage_breaker(monkeypatch):
    engine = create_engine("sqlite://")
    q.CandidateQueue.__table__.create(engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(q, "SessionLocal", sessions)
    monkeypatch.setattr(q, "limit", lambda: 6)
    monkeypatch.setenv("CANDIDATE_ADAPTIVE_BATCH", "true")
    monkeypatch.delenv("BUSINESS_PRESCREEN", raising=False)
    monkeypatch.delenv("CANDIDATE_QUOTA_RECOVERY", raising=False)
    for i in range(6):
        q.enqueue(RawOpportunity("Issuer", "Audit RFP", "Source", f"https://example.org/{i}", "Tender"))
    calls = []
    def process(raw):
        calls.append(raw)
        if len(calls) <= 3:
            notice_sections._section_progress.set(1)
            return "retry"
        return "rejected"
    monkeypatch.setattr(worker, "process_one", process)
    totals = worker.drain()
    assert totals["attempted"] == 6 and totals["deferred"] == 3
    assert q.counts() == {"DONE": 3, "PENDING": 3}


def test_primary_pass_precedes_and_limits_recovery(monkeypatch):
    calls=[]
    monkeypatch.setattr(q, "ensure_queue", lambda: None)
    monkeypatch.setattr(q, "reprioritize_pending", lambda p: 0)
    monkeypatch.setattr(q, "counts", lambda: {"PENDING": 58})
    monkeypatch.setattr(worker, "load_active_company_profiles", lambda _: [SimpleNamespace(company_id=1)])
    monkeypatch.setattr(worker, "discover", lambda p: (calls.append("discovery") or (1,1,0)))
    monkeypatch.setattr(worker, "drain", lambda: (calls.append("primary") or dict(errors=0,deferred=0)))
    def positive(ids, limit):
        assert fallback.secondary_work_enabled()
        assert limit == 1
        calls.append("positive")
        return 0,0
    monkeypatch.setattr(recovery, "run_positive_rechecks", positive)
    monkeypatch.setattr(recovery, "run_quality_recovery", lambda **kw: pytest.fail("Generic recovery should yield"))
    monkeypatch.setenv("QUALITY_RECOVERY", "true")
    monkeypatch.delenv("QUEUE_PROCESS_ONLY", raising=False)
    worker.run_queued_scan()
    assert calls == ["discovery","primary","positive"]
