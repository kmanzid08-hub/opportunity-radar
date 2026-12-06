"""Shared quota rejection must not spend a local provider allowance."""
import pytest
from app.intelligence import free_api_fallback as fallback


def config():
    return fallback.ProviderConfig(
        name="nvidia", model="nvidia/nemotron-3.5-lightning-30b-a3b",
        base_url="https://integrate.api.nvidia.com/v1",
        api_key="test-only", rpm=1, tpm=1000, rpd=1, tpd=1000,
    )


def test_refund_unsent_restores_minute_and_daily_budget():
    budget = fallback.RequestBudget(config(), clock=lambda: 100.0)
    assert budget.reserve(600)
    assert not budget.reserve(600)
    budget.refund_unsent(600)
    assert budget.reserve(600)


def test_refund_unsent_does_not_touch_other_reservations():
    cfg = config()
    cfg = fallback.ProviderConfig(
        name=cfg.name, model=cfg.model, base_url=cfg.base_url,
        api_key=cfg.api_key, rpm=3, tpm=2000, rpd=3, tpd=2000,
    )
    budget = fallback.RequestBudget(cfg, clock=lambda: 100.0)
    assert budget.reserve(700)
    assert budget.reserve(900)
    budget.refund_unsent(900)
    assert budget.reserve(900)
    assert not budget.reserve(900)


def test_shared_rejection_refunds_local_budget(monkeypatch):
    old = config()
    cfg = fallback.ProviderConfig(
        name=old.name, model=old.model, base_url=old.base_url,
        api_key=old.api_key, rpm=1, tpm=5000, rpd=1, tpd=5000,
    )
    budget = fallback.RequestBudget(cfg)
    monkeypatch.setattr(fallback, "_get_budget", lambda _: budget)
    monkeypatch.setattr(fallback, "_reserve_shared_budget", lambda *_: False)
    with pytest.raises(fallback.FreeAPIError, match="shared provider budget unavailable"):
        fallback._attempt(
            cfg, prompt="Example", system_instruction="Classify",
            response_schema=None, before_attempt=None,
        )
    assert budget.reserve(600)
