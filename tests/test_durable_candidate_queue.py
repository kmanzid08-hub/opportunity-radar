from datetime import date, timedelta
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import candidate_queue as q
from app import queued_scanner as worker
from app.schemas import RawOpportunity


def setup_queue(monkeypatch):
    engine = create_engine("sqlite://")
    q.CandidateQueue.__table__.create(engine)
    monkeypatch.setattr(q, "SessionLocal", sessionmaker(bind=engine))
    return engine


def candidate(title="Independent financial audit", url="https://example.org/notice"):
    return RawOpportunity("Issuer", title, "Source", url, "Request for proposal", date(2027, 1, 15))


def test_persistence_deduplication_and_retry(monkeypatch):
    setup_queue(monkeypatch)
    raw = candidate()
    assert q.enqueue(raw)
    assert not q.enqueue(raw)
    key, token, loaded, attempts = q.claim()
    assert loaded == raw and attempts == 1
    assert q.claim() is None
    q.finish(key, token, error="provider_unavailable", attempts=attempts)
    assert q.counts() == {"PENDING": 1}
    assert q.claim() is None
    stamp = q.now() + timedelta(hours=1)
    monkeypatch.setattr(q, "now", lambda: stamp)
    key, token, loaded, attempts = q.claim()
    assert attempts == 2
    q.finish(key, token)
    assert q.counts() == {"DONE": 1}
    assert not q.enqueue(raw)


def test_priority_and_changed_content(monkeypatch):
    setup_queue(monkeypatch)
    assert q.enqueue(candidate("Driver vacancy", "https://example.org/driver"))
    assert q.enqueue(candidate())
    assert q.enqueue(candidate("Revised independent financial audit"))
    _, _, raw, _ = q.claim()
    assert "audit" in raw.title
    assert q.counts() == {"PENDING": 2, "RUNNING": 1}


def test_expired_lease_recovered(monkeypatch):
    setup_queue(monkeypatch)
    q.enqueue(candidate())
    key, first, _, _ = q.claim()
    stamp = q.now() + timedelta(hours=1)
    monkeypatch.setattr(q, "now", lambda: stamp)
    key2, second, _, attempts = q.claim()
    assert key2 == key and second != first and attempts == 2


def test_circuit_breaker_retains_remaining_candidates(monkeypatch):
    setup_queue(monkeypatch)
    for i in range(6):
        q.enqueue(candidate(url=f"https://example.org/{i}"))
    monkeypatch.setattr(q, "limit", lambda: 6)
    monkeypatch.setattr(worker, "process_one", lambda raw: "retry")
    result = worker.drain()
    assert result["attempted"] == 3
    assert result["deferred"] == 3
    assert q.counts() == {"PENDING": 6}


def test_batch_is_bounded(monkeypatch):
    setup_queue(monkeypatch)
    for i in range(6):
        q.enqueue(candidate(url=f"https://example.org/{i}"))
    monkeypatch.setattr(q, "limit", lambda: 2)
    monkeypatch.setattr(worker, "process_one", lambda raw: "rejected")
    result = worker.drain()
    assert result["attempted"] == 2
    assert q.counts() == {"PENDING": 4, "DONE": 2}


def test_urgent_tender_precedes_expired_notice_and_vacancy(monkeypatch):
    setup_queue(monkeypatch)
    stamp = q.now()
    urgent = candidate("Request for proposals for financial audit", "https://example.org/urgent")
    urgent.deadline = stamp.date() + timedelta(days=3)
    expired = candidate("Request for proposals for financial audit", "https://example.org/expired")
    expired.deadline = stamp.date() - timedelta(days=1)
    vacancy = candidate("Finance Officer", "https://example.org/vacancy")
    vacancy.deadline = stamp.date() + timedelta(days=3)
    for raw in (expired, vacancy, urgent):
        assert q.enqueue(raw)
    assert q.claim()[2].source_url == urgent.source_url


def test_fifo_slot_prevents_starvation(monkeypatch):
    setup_queue(monkeypatch)
    stamp = q.now()
    monkeypatch.setattr(q, "now", lambda: stamp)
    q.enqueue(candidate("Driver vacancy", "https://example.org/old"))
    monkeypatch.setattr(q, "now", lambda: stamp + timedelta(seconds=1))
    q.enqueue(candidate("Request for proposals for financial audit", "https://example.org/new"))
    assert q.claim(oldest_first=True)[2].source_url.endswith("/old")


def test_adaptive_batch_expands_when_healthy(monkeypatch):
    setup_queue(monkeypatch)
    monkeypatch.setenv("CANDIDATE_ADAPTIVE_BATCH", "true")
    monkeypatch.setattr(q, "limit", lambda: 24)
    for i in range(30):
        q.enqueue(candidate(url=f"https://example.org/{i}"))
    monkeypatch.setattr(worker, "process_one", lambda raw: "rejected")
    result = worker.drain()
    assert result["attempted"] == 24
    assert q.counts() == {"PENDING": 6, "DONE": 24}


def test_adaptive_batch_still_pauses_on_failures(monkeypatch):
    setup_queue(monkeypatch)
    monkeypatch.setenv("CANDIDATE_ADAPTIVE_BATCH", "true")
    monkeypatch.setattr(q, "limit", lambda: 48)
    for i in range(10):
        q.enqueue(candidate(url=f"https://example.org/{i}"))
    monkeypatch.setattr(worker, "process_one", lambda raw: "retry")
    result = worker.drain()
    assert result["attempted"] == 3
    assert result["deferred"] == 3
    assert q.counts() == {"PENDING": 10}
