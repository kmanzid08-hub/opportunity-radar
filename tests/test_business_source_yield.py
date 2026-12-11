from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import candidate_queue as q
from app.candidate_prescreen import clear_employment_reason, business_source_order
from app.schemas import RawOpportunity


def raw(title, description):
    return RawOpportunity("Issuer", title, "Public source", "https://example.org/notice", description)


def test_clear_employment_needs_multiple_signals():
    assert clear_employment_reason(raw("Finance Officer", "Employment contract. Job responsibilities. Salary scale."))
    assert not clear_employment_reason(raw("Finance Officer", "Job description."))
    assert not clear_employment_reason(raw("Accountant", ""))


def test_business_and_ambiguous_listings_are_protected():
    text = "Employment contract. Job responsibilities. Salary scale. Request for proposals."
    assert not clear_employment_reason(raw("Procurement Officer", text))
    assert not clear_employment_reason(raw("Recruitment services", "Employment contract. Job responsibilities. Salary scale."))
    assert not clear_employment_reason(raw("External audit services", "Financial statement audit."))


def test_source_selection_reserves_fair_rotation():
    sources = [
        SimpleNamespace(id=1, monitor_url="https://example.org/about", source_type="Unknown"),
        SimpleNamespace(id=2, monitor_url="https://example.org/careers", source_type="Job Portal"),
        SimpleNamespace(id=3, monitor_url="https://example.org/procurement", source_type="Unknown"),
        SimpleNamespace(id=4, monitor_url="https://example.org/tenders", source_type="Unknown"),
        SimpleNamespace(id=5, monitor_url="https://example.org/consultancy", source_type="Unknown"),
    ]
    assert [s.id for s in business_source_order(sources, 4)] == [3, 4, 1, 2]


def test_checkpoint_catches_up_after_morning_window(monkeypatch):
    engine = create_engine("sqlite://")
    q.ScanCheckpoint.__table__.create(engine)
    monkeypatch.setattr(q, "SessionLocal", sessionmaker(bind=engine))
    stamp = datetime(2026, 12, 11, 15, tzinfo=timezone.utc)
    assert q.job_board_due(stamp)
    q.complete_job_board(stamp)
    assert not q.job_board_due(stamp + timedelta(hours=2))
    assert q.job_board_due(stamp + timedelta(days=1))


def test_screened_payload_retained(monkeypatch):
    engine = create_engine("sqlite://")
    q.CandidateQueue.__table__.create(engine)
    monkeypatch.setattr(q, "SessionLocal", sessionmaker(bind=engine))
    original = raw("Finance Officer", "Job responsibilities. Salary scale.")
    assert q.enqueue(original)
    key, token, candidate, attempts = q.claim()
    q.finish(key, token, screened=True)
    assert q.counts() == {"SCREENED": 1}
    assert q.claim() is None
    with q.SessionLocal() as db:
        assert q.unpack(db.get(q.CandidateQueue, key).payload) == original
