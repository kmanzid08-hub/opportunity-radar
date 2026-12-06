"""Regression tests for provider output failure classification.

Tests contain no API credentials and make no external requests.
"""
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from app.intelligence import free_api_fallback as fallback
from app.intelligence.opportunity_analyzer import (
    MAX_OPPORTUNITY_CONTENT_CHARS,
    _bounded_page_content,
)


class MinimalResult(BaseModel):
    decision: str


def _response(body, finish_reason="stop"):
    return SimpleNamespace(
        choices=[SimpleNamespace(
            finish_reason=finish_reason,
            message=SimpleNamespace(content=body),
        )],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=50, total_tokens=60),
    )


@pytest.fixture
def provider(monkeypatch):
    class Budget:
        def reserve(self, tokens):
            return True

        def record_success(self):
            pass

    monkeypatch.setattr(fallback, "_get_budget", lambda config: Budget())
    monkeypatch.setattr(fallback, "_reserve_shared_budget", lambda config, tokens: True)
    monkeypatch.setattr("app.beta_security.reserve_ai_attempt", lambda: None)

    config = fallback.ProviderConfig(
        name="nvidia",
        model="nvidia/nemotron-3.5-lightning-30b-a3b",
        base_url="https://integrate.api.nvidia.com/v1",
        api_key="test-only",
        rpm=32, tpm=40000, rpd=3000, tpd=3000000,
    )

    def call(response):
        class Client:
            def __init__(self, **kwargs):
                self.chat = SimpleNamespace(
                    completions=SimpleNamespace(create=lambda **kwargs: response)
                )
        monkeypatch.setattr("openai.OpenAI", Client)
        return fallback._attempt(
            config, prompt="Example public tender", system_instruction="Return JSON",
            response_schema=MinimalResult, before_attempt=None,
        )

    return call


def test_provider_accepts_valid_json(provider):
    assert provider(_response('{"decision":"ACCEPT"}')).decision == "ACCEPT"


def test_provider_accepts_fenced_json(provider):
    assert provider(_response('```json\n{"decision":"REVIEW"}\n```')).decision == "REVIEW"


@pytest.mark.parametrize("response, reason", [
    (_response(None), "Empty provider response"),
    (_response('{"decision":', finish_reason="length"), "Truncated provider response"),
    (_response('{"not_decision":1}'), "Invalid structured provider response"),
])
def test_provider_fails_closed_on_invalid_output(provider, response, reason):
    with pytest.raises(fallback.FreeAPIError, match=reason):
        provider(response)


def test_bounded_page_content_retains_head_and_tail():
    content = "BEGIN" + "a" * 40000 + "FINAL ELIGIBILITY CLAUSE"
    bounded = _bounded_page_content(content)
    assert bounded.startswith("BEGIN")
    assert bounded.endswith("FINAL ELIGIBILITY CLAUSE")
    assert len(bounded) <= MAX_OPPORTUNITY_CONTENT_CHARS + 50
