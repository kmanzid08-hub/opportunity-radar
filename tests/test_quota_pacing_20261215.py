"""Quota pacing regressions using simulated clocks and mocked provider calls."""
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import candidate_queue as q, queued_scanner as worker
from app.beta_models import BetaUsage
from app.intelligence import free_api_fallback as f
from app.intelligence.schemas import OpportunityAnalysis, CompanyMatch
from app.schemas import RawOpportunity


class Clock:
    def __init__(self, now=1000.0):
        self.now = now
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def config(name="nvidia", **overrides):
    fields = dict(name=name, model="test", base_url="https://example.org",
                  api_key="test-only", rpm=32, tpm=40000, rpd=100, tpd=1000000)
    fields.update(overrides)
    return f.ProviderConfig(**fields)


def notice():
    return OpportunityAnalysis(decision="REVIEW", confidence=40,
        reason="Evidence needs independent review", opportunity_type="UNKNOWN", status="UNKNOWN")


def test_rolling_window_calculates_exact_earliest_capacity():
    clock = Clock()
    budget = f.RequestBudget(config(tpm=1000, rpm=3), clock=clock)
    assert budget.reserve(400)
    clock.now += 20
    assert budget.reserve(400)
    clock.now += 20
    assert not budget.reserve(700)
    assert f._budget_denial.get() == ("local_minute", 40.5)
    clock.now += 20.5
    assert not budget.reserve(700)
    assert f._budget_denial.get() == ("local_minute", 20.0)
    clock.now += 20
    assert budget.reserve(700)


def test_daily_limit_and_circuit_take_precedence_over_minute_wait():
    clock = Clock()
    budget = f.RequestBudget(config(tpm=1000, tpd=1000, rpd=1, rpm=1), clock=clock)
    assert budget.reserve(800)
    assert not budget.reserve(300)
    assert f._budget_denial.get() == ("local_daily", 0.0)
    budget.pause(300)
    assert not budget.reserve(100)
    assert f._budget_denial.get() == ("local_outage", 0.0)


def test_shared_minute_and_daily_classified_and_reservations_unchanged(monkeypatch):
    db_engine = create_engine("sqlite://")
    BetaUsage.__table__.create(db_engine)
    import app.database as database
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=db_engine))
    monkeypatch.setenv("AI_SHARED_PROVIDER_BUDGETS", "true")
    monkeypatch.delenv("AI_SECONDARY_BUDGET", raising=False)

    class FrozenTime(datetime):
        current = datetime(2026, 12, 15, 18, 30, 40, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr(f, "datetime", FrozenTime)
    cfg = config(tpm=1000, tpd=2000)
    assert f._reserve_shared_budget(cfg, 800)
    assert not f._reserve_shared_budget(cfg, 300)
    assert f._budget_denial.get() == ("shared_minute", 20.5)
    FrozenTime.current += timedelta(seconds=21)
    assert f._reserve_shared_budget(cfg, 1000)
    assert not f._reserve_shared_budget(cfg, 300)
    assert f._budget_denial.get() == ("shared_daily", 0.0)


def test_real_reservation_resumes_same_request_without_double_charge(monkeypatch):
    clock = Clock()
    cfg = config(rpm=1)
    budget = f.RequestBudget(cfg, clock=clock)
    assert budget.reserve(1000)
    clock.now += 45
    monkeypatch.setattr(f, "enabled_configs", lambda: [cfg])
    monkeypatch.setattr(f, "_get_budget", lambda c: budget)
    monkeypatch.setattr(f, "_reserve_shared_budget", lambda *args: True)
    monkeypatch.delenv("AI_SECONDARY_BUDGET", raising=False)
    charges, sends = [], []
    monkeypatch.setattr("app.beta_security.reserve_ai_attempt", lambda: charges.append(clock()))
    def create(**kwargs):
        sends.append(clock())
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop",
            message=SimpleNamespace(content=json.dumps(notice().model_dump(mode="json"))))],
            usage=None)
    monkeypatch.setattr("openai.OpenAI", lambda **kw: SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    with f.pace_primary_requests(deadline=clock()+600, clock=clock, sleep=clock.sleep) as pace:
        result = f.generate_structured("Public notice evidence", OpportunityAnalysis)
        assert result.decision.value == "REVIEW"
        assert pace.recovered == 1 and pace.pauses == 1
    assert clock.sleeps == [15.5]
    assert sends == charges == [1060.5]
    assert not f.primary_pacing_enabled()


def test_try_available_alternative_before_waiting(monkeypatch):
    clock = Clock()
    configs = [config("nvidia"), config("groq")]
    monkeypatch.setattr(f, "enabled_configs", lambda: configs)
    monkeypatch.setattr(f, "_structured_route", lambda *args: configs)
    monkeypatch.delenv("AI_SECONDARY_BUDGET", raising=False)
    attempts = []
    def attempt(cfg, **kw):
        attempts.append(cfg.name)
        if cfg.name == "nvidia":
            raise f.FreeAPIBudgetDeferred("minute", reason="local_minute", wait_seconds=30)
        return notice()
    monkeypatch.setattr(f, "_attempt", attempt)
    with f.pace_primary_requests(deadline=clock()+600, clock=clock, sleep=clock.sleep) as pace:
        assert f.generate_structured("Public", OpportunityAnalysis) == notice()
        assert pace.recovered == 0
    assert attempts == ["nvidia","groq"] and clock.sleeps == []


def test_earliest_provider_reset_wins_and_invalid_response_not_repeated(monkeypatch):
    clock = Clock()
    configs = [config("nvidia"), config("groq")]
    monkeypatch.setattr(f, "enabled_configs", lambda: configs)
    monkeypatch.setattr(f, "_structured_route", lambda *args: configs)
    monkeypatch.delenv("AI_SECONDARY_BUDGET", raising=False)
    attempts = []
    def attempt(cfg, **kw):
        attempts.append(cfg.name)
        if attempts.count(cfg.name) == 1:
            raise f.FreeAPIBudgetDeferred("minute", reason="shared_minute",
                                         wait_seconds=10 if cfg.name=="groq" else 30)
        if cfg.name == "groq":
            raise f.FreeAPIError("Invalid structured provider response.")
        return notice()
    monkeypatch.setattr(f, "_attempt", attempt)
    with f.pace_primary_requests(deadline=clock()+600, clock=clock, sleep=clock.sleep) as pace:
        assert f.generate_structured("Public", OpportunityAnalysis) == notice()
        assert pace.recovered == 1
    assert attempts == ["nvidia","groq","groq","nvidia"]
    assert clock.sleeps == [10.0,20.0]


@pytest.mark.parametrize("reason", ["local_daily","shared_daily","secondary_daily","local_outage",
                                     "shared_outage","request_too_large","shared_storage"])
def test_no_wait_for_nonminute_deferrals(monkeypatch, reason):
    clock = Clock()
    monkeypatch.setattr(f, "enabled_configs", lambda: [config()])
    monkeypatch.delenv("AI_SECONDARY_BUDGET", raising=False)
    calls=[]
    def attempt(*args, **kw):
        calls.append(1)
        raise f.FreeAPIBudgetDeferred("blocked", reason=reason)
    monkeypatch.setattr(f,"_attempt",attempt)
    with f.pace_primary_requests(deadline=clock()+600, clock=clock, sleep=clock.sleep):
        with pytest.raises(f.FreeAPIError):
            f.generate_structured("Public",OpportunityAnalysis)
    assert calls==[1] and not clock.sleeps


@pytest.mark.parametrize("deadline,allowance", [(55,300),(600,9)])
def test_wait_bound_preserves_scan_deadline(monkeypatch, deadline, allowance):
    clock=Clock()
    monkeypatch.setattr(f,"enabled_configs",lambda:[config()])
    monkeypatch.delenv("AI_SECONDARY_BUDGET", raising=False)
    def attempt(*args,**kw):
        raise f.FreeAPIBudgetDeferred("minute",reason="local_minute",wait_seconds=15)
    monkeypatch.setattr(f,"_attempt",attempt)
    with f.pace_primary_requests(deadline=clock()+deadline,max_wait_seconds=allowance,
                                 clock=clock,sleep=clock.sleep):
        with pytest.raises(f.FreeAPIError):
            f.generate_structured("Public",OpportunityAnalysis)
    assert not clock.sleeps


def test_secondary_and_private_work_never_inherit_primary_wait(monkeypatch):
    clock=Clock()
    monkeypatch.setattr(f,"enabled_configs",lambda:[config()])
    monkeypatch.delenv("AI_SECONDARY_BUDGET", raising=False)
    monkeypatch.delenv("COMMUNITY_API_ALLOW_COMPANY_DATA",raising=False)
    calls=[]
    def attempt(*args,**kw):
        calls.append(1)
        raise f.FreeAPIBudgetDeferred("minute",reason="local_minute",wait_seconds=10)
    monkeypatch.setattr(f,"_attempt",attempt)
    with f.pace_primary_requests(deadline=clock()+600,clock=clock,sleep=clock.sleep):
        with f.secondary_work(), pytest.raises(f.FreeAPIError):
            f.generate_structured("Public",OpportunityAnalysis)
        with pytest.raises(f.FreeAPIError,match="company-private"):
            f.generate_structured("Confidential profile",CompanyMatch)
    assert calls==[1] and not clock.sleeps


def test_queue_does_not_double_wait_after_pacing(monkeypatch):
    db_engine=create_engine("sqlite://")
    q.CandidateQueue.__table__.create(db_engine)
    monkeypatch.setattr(q,"SessionLocal",sessionmaker(bind=db_engine))
    monkeypatch.setattr(q,"limit",lambda:6)
    monkeypatch.setenv("CANDIDATE_QUOTA_PACING","true")
    monkeypatch.setenv("CANDIDATE_QUOTA_RECOVERY","true")
    monkeypatch.setenv("CANDIDATE_ADAPTIVE_BATCH","true")
    monkeypatch.delenv("BUSINESS_PRESCREEN",raising=False)
    monkeypatch.delenv("BACKLOG_DISCOVERY_CONTROL",raising=False)
    monkeypatch.setattr(worker.time,"sleep",lambda _:pytest.fail("Coarse duplicate wait"))
    for i in range(6):
        q.enqueue(RawOpportunity("Issuer","Audit RFP","Source",f"https://example.org/{i}","Tender"))
    def process(raw):
        assert f.primary_pacing_enabled()
        f._note_budget_denial("local_minute",30)
        return "retry"
    monkeypatch.setattr(worker,"process_one",process)
    result=worker.drain()
    assert result["attempted"]==3 and result["deferred"]==3
    assert q.counts()=={"PENDING":6} and not f.primary_pacing_enabled()
