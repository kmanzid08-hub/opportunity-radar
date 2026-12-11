from datetime import date
from types import SimpleNamespace

from app import direct_tender_discovery as discovery
from app import quality_audit, source_yield, feedback
from app.intelligence.schemas import OpportunityAnalysis
from app.schemas import RawOpportunity


def test_search_queries_exclude_private_profile_details():
    profile = SimpleNamespace(profile={
        "name": "PRIVATE COMPANY",
        "services": ["Audit for confidential client", "Feasibility study"],
        "experience": {"track_record": ["PRIVATE PROJECT"]},
    })
    queries = discovery.queries_for_profiles([profile])
    assert any("external audit" in query for query in queries)
    assert any("feasibility study" in query for query in queries)
    assert all("PRIVATE" not in query and "confidential" not in query for query in queries)


def test_direct_discovery_enqueues_fetched_evidence_only(monkeypatch):
    saved = []
    checkpoints = []
    monkeypatch.setattr(discovery, "due", lambda key: True)
    monkeypatch.setattr(discovery, "complete", checkpoints.append)
    monkeypatch.setattr(discovery.q, "enqueue", lambda raw, profiles: saved.append(raw) or True)
    results = [SimpleNamespace(url="https://example.org/a"), SimpleNamespace(url="https://example.org/b")]
    raw = RawOpportunity(None, "External audit RFP", "example.org", results[0].url, "Original tender text")
    fetcher = SimpleNamespace(fetch=lambda result: raw if result.url == raw.source_url else None)
    assert discovery.discover([], search=lambda query: results, fetcher=fetcher) == (1, 1, 0)
    assert saved == [raw]
    assert len(checkpoints) == 1


def test_failed_search_not_checkpointed(monkeypatch):
    monkeypatch.setattr(discovery, "due", lambda key: True)
    monkeypatch.setattr(discovery, "complete", lambda key: __import__("pytest").fail("Failure checkpointed"))
    def fail(query):
        raise RuntimeError("unavailable")
    assert discovery.discover([], search=fail, fetcher=object()) == (0, 0, 1)


def test_source_ranking_balances_quality_and_rotation():
    def source(id, domain):
        return SimpleNamespace(id=id, monitor_url=f"https://{domain}/tenders",
                               source_role="AUTHORITATIVE", source_type="Procurement Portal",
                               consecutive_failures=0)
    sources = [source(1, "old.example"), source(2, "new.example"), source(3, "good.example"), source(4, "poor.example")]
    stats = {"good.example": {"samples":20,"verified":18,"relevant":15,"fresh":18},
             "poor.example": {"samples":20,"verified":1,"relevant":0,"fresh":0}}
    selected = source_yield.rank_sources(sources, 2, stats)
    assert [s.id for s in selected] == [3, 1]


def test_sparse_source_statistics_are_shrunk():
    assert source_yield.quality_score(samples=0, verified=0, relevant=0, authority=.5, freshness=.5, reliability=1) == 55.0


def test_feedback_is_bounded_and_does_not_change_match_score():
    weights = feedback.feedback_weights([("Audit", "Interested")]*20 + [("Research", "Not relevant")]*20)
    assert 0 < weights["Audit"] < 5
    assert -5 < weights["Research"] < 0
    assert feedback.ranking_adjustment(weights, "Audit", "Not eligible") == -5
    assert feedback.workspace_feedback_weights(None) == {}


def test_missing_evidence_is_not_invented():
    analysis = OpportunityAnalysis(decision="ACCEPT", confidence=90, reason="notice",
        title="Audit tender", opportunity_type="TENDER", status="ACTIVE", deadline=date(2026,12,31))
    missing = quality_audit.missing_evidence(analysis)
    assert "Submission deadline" not in missing
    assert "Applicant eligibility" in missing
    assert "Original issuer notice" in missing
    assert "Professional qualifications" in missing


def test_rejection_audit_retains_screened_record_and_flags_disagreement(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app import candidate_queue as q
    from app.models import AIOpportunityAnalysis
    engine = create_engine("sqlite://")
    q.CandidateQueue.__table__.create(engine)
    q.ScanCheckpoint.__table__.create(engine)
    AIOpportunityAnalysis.__table__.create(engine)
    monkeypatch.setattr(q, "SessionLocal", sessionmaker(bind=engine))
    raw = RawOpportunity(None, "Audit RFP", "example.org", "https://example.org/notice",
                         "Original public tender")
    assert q.enqueue(raw)
    key, token, _, _ = q.claim()
    q.finish(key, token, screened=True)
    second = OpportunityAnalysis(decision="ACCEPT", confidence=95, reason="Explicit RFP",
        title="Audit RFP", summary="External financial audit", opportunity_type="TENDER", status="ACTIVE")
    monkeypatch.setattr(quality_audit, "analyze_opportunity", lambda **kw: second)
    assert quality_audit.run_rejection_audit() == (1, 1, 0)
    assert q.counts() == {"SCREENED": 1}
    with q.SessionLocal() as db:
        assert db.get(q.ScanCheckpoint, "quality-miss:" + key) is not None
        assert db.get(q.CandidateQueue, key).state == "SCREENED"
    assert quality_audit.run_rejection_audit() == (0, 0, 0)
