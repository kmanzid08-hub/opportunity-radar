from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app import search_budget as budget, scanner
from app.source_discovery import SourceDiscovery
from app import direct_tender_discovery as direct


@pytest.fixture
def local(monkeypatch):
    engine = create_engine("sqlite://")
    budget.State.__table__.create(engine)
    monkeypatch.setattr(budget, "SessionLocal", sessionmaker(bind=engine))
    at = datetime(2026, 12, 31, 22, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(budget, "now", lambda: at)
    return at


def test_monthly_stop_shared_and_recovers(local, monkeypatch):
    calls = []
    def get(*args, **kwargs):
        calls.append(True)
        return SimpleNamespace(status_code=402, text='{"usage_limit_type":"monthly"}', headers={})
    obj = SourceDiscovery.__new__(SourceDiscovery)
    obj.session = SimpleNamespace(get=get)
    with pytest.raises(budget.SearchPaused):
        obj._search("test")
    with pytest.raises(budget.SearchPaused):
        budget.reserve("direct")
    assert len(calls) == 1
    monkeypatch.setattr(budget, "now", lambda: local + timedelta(hours=2))
    budget.reserve("direct")


def test_daily_limits(local):
    for channel, limit in (("direct", 8), ("publisher", 18)):
        for _ in range(limit):
            budget.reserve(channel)
        with pytest.raises(budget.SearchPaused):
            budget.reserve(channel)


def test_paused_does_not_complete_query(monkeypatch):
    monkeypatch.setattr(direct, "due", lambda key: True)
    monkeypatch.setattr(direct, "complete", lambda key: pytest.fail("lost retry"))
    def paused(query):
        raise budget.SearchPaused("monthly")
    assert direct.discover([], search=paused, fetcher=object()) == (0, 0, 0)


def test_kigali_and_pursuit(local, monkeypatch):
    monkeypatch.setattr(scanner, "current_utc_time", lambda: local)
    for status, lead, expected in [("Interested", False, "Interested"), ("New", True, "New"),
                                   ("Preparing proposal", False, "Preparing proposal"),
                                   ("Applied", False, "Applied"), ("New", False, "Expired")]:
        item = SimpleNamespace(deadline=local.date(), is_lead=lead, status=status, is_expired=False)
        scanner.update_expiry_status(item)
        assert item.status == expected and item.is_expired
    assert not scanner.opportunity_has_expired(None)
    assert not scanner.opportunity_has_expired((local + timedelta(days=1)).date())


def test_retry_and_dead_link(local):
    assert budget.cooldown(429, "7200", local) == local + timedelta(hours=2)
    assert budget.cooldown(404, None, local) == local + timedelta(days=7)
