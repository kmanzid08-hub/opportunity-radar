"""No provider calls in these tests: all API calls are mocked."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock
import json

import pytest
from pydantic import BaseModel

from app.intelligence import free_api_fallback as free
from app.intelligence import gemini_client
from app.intelligence.gemini_client import (
    GeminiAPIError, GeminiClient, GeminiConfig,
)
from app.intelligence.gemini_diagnostics import GeminiDiagnostic


class Sample(BaseModel):
    value: int


@pytest.fixture(autouse=True)
def allow_test_schema(monkeypatch):
    # Test schema is not one of the two real public classification schemas.
    monkeypatch.setenv("COMMUNITY_API_ALLOW_COMPANY_DATA", "true")


def test_company_private_workflows_not_sent_by_default(monkeypatch):
    monkeypatch.delenv("COMMUNITY_API_ALLOW_COMPANY_DATA", raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "fake")
    monkeypatch.setenv("GROQ_FALLBACK_ENABLED", "true")
    import openai
    sdk = Mock()
    monkeypatch.setattr(openai, "OpenAI", sdk)
    with pytest.raises(free.FreeAPIError, match="company-private"):
        free.generate_structured("private profile", Sample)
    sdk.assert_not_called()


def test_generic_text_requires_explicit_privacy_opt_in(monkeypatch):
    monkeypatch.delenv("COMMUNITY_API_ALLOW_COMPANY_DATA", raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "fake")
    monkeypatch.setenv("GROQ_FALLBACK_ENABLED", "true")
    import openai
    sdk = Mock()
    monkeypatch.setattr(openai, "OpenAI", sdk)
    with pytest.raises(free.FreeAPIError, match="unspecified/private text"):
        free.generate_text("Confidential company bid dossier")
    sdk.assert_not_called()


def configured(name="groq", **overrides):
    d = dict(
        name=name, model="openai/gpt-oss-120b" if name == "groq" else "nvidia/nemotron-3.5-lightning-30b-a3b",
        base_url="https://api.groq.com/openai/v1"
        if name == "groq" else "https://integrate.api.nvidia.com/v1",
        api_key="fake-only", rpm=25, tpm=7000, rpd=900, tpd=180000,
    )
    d.update(overrides)
    return free.ProviderConfig(**d)


def mock_response(value=11, *, input_tokens=300, output_tokens=32):
    return SimpleNamespace(
        choices=[SimpleNamespace(
            finish_reason="stop",
            message=SimpleNamespace(content=json.dumps({"value": value})),
        )],
        usage=SimpleNamespace(
            prompt_tokens=input_tokens, completion_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
        ),
    )


def test_all_community_providers_off_without_explicit_opt_in(monkeypatch):
    for provider in ("GROQ", "NVIDIA"):
        monkeypatch.setenv(f"{provider}_API_KEY", "secret-test-only")
        monkeypatch.delenv(f"{provider}_FALLBACK_ENABLED", raising=False)
    assert not free.any_enabled()
    assert free.enabled_configs() == []
    with pytest.raises(free.FreeAPIError):
        free.generate_structured("document", Sample)


def test_groq_free_defaults_under_its_published_limits(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "fake")
    monkeypatch.setenv("GROQ_FALLBACK_ENABLED", "true")
    monkeypatch.delenv("NVIDIA_FALLBACK_ENABLED", raising=False)
    (config,) = free.enabled_configs()
    assert config.name == "groq"
    assert config.model == "openai/gpt-oss-120b"
    assert (config.rpm, config.tpm, config.rpd, config.tpd) == (
        25, 7000, 900, 180000,
    )


def test_budget_enforces_rpm_tpm_rpd_tpd_and_rollover():
    now = [1000.0]
    budget = free.RequestBudget(
        configured(rpm=2, tpm=4000, rpd=3, tpd=4500),
        clock=lambda: now[0],
    )
    assert budget.reserve(2000)
    assert budget.reserve(1900)
    assert not budget.reserve(1)  # RPM
    now[0] += 61
    assert budget.reserve(600)
    assert not budget.reserve(1)  # RPD
    now[0] += 86401
    assert budget.reserve(2000)


def test_large_document_skips_free_api_without_network_call(monkeypatch):
    config = configured(tpm=7000)
    monkeypatch.setattr(free, "enabled_configs", lambda: [config])
    import openai
    openai_sdk = Mock()
    monkeypatch.setattr(openai, "OpenAI", openai_sdk)
    with pytest.raises(free.FreeAPIError):
        free.generate_structured("x" * 40000, Sample)
    openai_sdk.assert_not_called()


def test_groq_uses_json_schema_and_validates_response(monkeypatch):
    config = configured()
    monkeypatch.setattr(free, "enabled_configs", lambda: [config])
    monkeypatch.setattr(free, "_get_budget", lambda _: free.RequestBudget(config))
    import openai
    capture = {}
    def create(**kwargs):
        capture.update(kwargs)
        return mock_response(72)
    monkeypatch.setattr(
        openai, "OpenAI",
        lambda **kwargs: SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        ),
    )
    calls = []
    import app.beta_security as security
    monkeypatch.setattr(security, "reserve_ai_attempt", lambda: calls.append("reserve"))
    actual = free.generate_structured(
        "Evidence only", Sample,
        system_instruction="Do not invent facts",
        before_attempt=lambda: calls.append("callback"),
    )
    assert actual.value == 72
    assert capture["model"] == "openai/gpt-oss-120b"
    assert capture["response_format"]["type"] == "json_schema"
    assert capture["response_format"]["json_schema"]["strict"] is False
    assert calls == ["reserve", "callback"]
    assert capture["messages"][0]["content"] == "Do not invent facts"


def test_nvidia_uses_available_model_and_validates_locally(monkeypatch):
    config = configured(name="nvidia")
    monkeypatch.setattr(free, "enabled_configs", lambda: [config])
    monkeypatch.setattr(free, "_get_budget", lambda _: free.RequestBudget(config))
    import openai
    capture = {}
    def create(**kwargs):
        capture.update(kwargs)
        return mock_response(13)
    monkeypatch.setattr(
        openai, "OpenAI",
        lambda **kwargs: SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        ),
    )
    assert free.generate_structured("some notice", Sample).value == 13
    assert capture["model"] == "nvidia/nemotron-3.5-lightning-30b-a3b"
    assert capture["response_format"] == {"type": "json_object"}
    assert "JSON schema" in capture["messages"][0]["content"]
    assert capture["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}
    assert "reasoning_effort" not in capture


def test_provider_rate_limit_opens_cooldown_and_falls_through(monkeypatch):
    primary = configured("groq")
    secondary = configured("nvidia")
    monkeypatch.setattr(free, "enabled_configs", lambda: [primary, secondary])
    first_budget = free.RequestBudget(primary, clock=lambda: 1000)
    second_budget = free.RequestBudget(secondary, clock=lambda: 1000)
    monkeypatch.setattr(
        free, "_get_budget",
        lambda c: first_budget if c.name == "groq" else second_budget,
    )
    import openai
    class RateLimitError(Exception):
        status_code = 429
    calls = []
    def create(**kwargs):
        calls.append(kwargs["model"])
        if kwargs["model"] == primary.model:
            raise RateLimitError("simulated")
        return mock_response(22)
    monkeypatch.setattr(
        openai, "OpenAI",
        lambda **kwargs: SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        ),
    )
    assert free.generate_structured("document 1", Sample).value == 22
    assert free.generate_structured("document 2", Sample).value == 22
    assert calls == [primary.model, secondary.model, secondary.model]


def test_gemini_failure_calls_enabled_free_api_before_openai(monkeypatch):
    from app.intelligence import openai_fallback
    monkeypatch.setenv("GROQ_API_KEY", "test")
    monkeypatch.setenv("GROQ_FALLBACK_ENABLED", "true")
    monkeypatch.setenv("OPENAI_FALLBACK_ENABLED", "true")
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    client = GeminiClient(GeminiConfig(api_key="fake"), max_attempts=1)
    monkeypatch.setattr(
        client, "_generate",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            GeminiAPIError(
                "temporarily down",
                diagnostic=GeminiDiagnostic("MODEL_UNAVAILABLE", 503, True),
            )
        ),
    )
    monkeypatch.setattr(free, "generate_structured",
                        lambda *_args, **_kwargs: Sample(value=14))
    monkeypatch.setattr(
        openai_fallback, "generate_structured",
        lambda *_args, **_kwargs: pytest.fail("OpenAI should not be called"),
    )
    assert client.generate_structured("notice", Sample).value == 14


def test_free_api_error_preserves_existing_paid_fallback(monkeypatch):
    from app.intelligence import openai_fallback
    monkeypatch.setenv("GROQ_API_KEY", "test")
    monkeypatch.setenv("GROQ_FALLBACK_ENABLED", "true")
    monkeypatch.setenv("OPENAI_FALLBACK_ENABLED", "true")
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    client = GeminiClient(GeminiConfig(api_key="fake"), max_attempts=1)
    monkeypatch.setattr(
        client, "_generate",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            GeminiAPIError(
                "down", diagnostic=GeminiDiagnostic("MODEL_UNAVAILABLE", 503, True)
            )
        ),
    )
    monkeypatch.setattr(free, "generate_structured",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(
                            free.FreeAPIError("budget exhausted")
                        ))
    monkeypatch.setattr(
        openai_fallback, "generate_structured",
        lambda *_args, **_kwargs: Sample(value=19),
    )
    assert client.generate_structured("notice", Sample).value == 19


def test_free_provider_round_robin_shares_first_choice():
    from app.intelligence import free_api_fallback as module
    first = configured("groq")
    second = configured("nvidia")
    original = module._route_sequence
    try:
        module._route_sequence = 0
        assert [c.name for c in module._ordered_configs([first, second])] == [
            "groq", "nvidia"
        ]
        assert [c.name for c in module._ordered_configs([first, second])] == [
            "nvidia", "groq"
        ]
        assert [c.name for c in module._ordered_configs([first, second])] == [
            "groq", "nvidia"
        ]
    finally:
        module._route_sequence = original


def test_shared_minute_and_day_token_budget_survives_processes(
    monkeypatch, isolated_session_factory,
):
    from app.intelligence import free_api_fallback as module
    from app import database
    from app.beta_models import BetaUsage
    monkeypatch.setenv("AI_SHARED_PROVIDER_BUDGETS", "true")
    monkeypatch.setattr(database, "SessionLocal", isolated_session_factory)
    cfg = configured("groq", rpm=2, tpm=6000, rpd=3, tpd=10000)
    assert module._reserve_shared_budget(cfg, 2800)
    assert module._reserve_shared_budget(cfg, 2800)
    assert not module._reserve_shared_budget(cfg, 1)
    with isolated_session_factory() as db:
        assert db.query(BetaUsage).count() == 4
    # A new function invocation starts with the same persistent counters.
    assert not module._reserve_shared_budget(cfg, 3000)


def test_gemini_uses_public_free_provider_before_google_sdk(monkeypatch):
    from app.intelligence.schemas import SourceAnalysis
    from app.intelligence import free_api_fallback as module
    monkeypatch.setenv("GROQ_API_KEY", "test")
    monkeypatch.setenv("GROQ_FALLBACK_ENABLED", "true")
    sdk = Mock()
    client = GeminiClient(
        GeminiConfig(api_key="fake-key"), client_factory=lambda **_: sdk
    )
    mock_result = SourceAnalysis(
        decision="ACCEPT", confidence=95, reason="Public tender notices"
    )
    monkeypatch.setattr(
        module, "generate_structured",
        lambda *args, **kwargs: mock_result,
    )
    assert client.generate_structured(
        "public publisher", SourceAnalysis
    ) == mock_result
    sdk.assert_not_called()


def test_gemini_handles_public_requests_when_both_free_budgets_empty(monkeypatch):
    from app.intelligence.schemas import SourceAnalysis
    from app.intelligence import free_api_fallback as module
    monkeypatch.setenv("GROQ_API_KEY", "test")
    monkeypatch.setenv("GROQ_FALLBACK_ENABLED", "true")
    monkeypatch.setattr(
        module, "generate_structured",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            module.FreeAPIError("both providers exhausted")
        ),
    )
    expected = SourceAnalysis(
        decision="REVIEW", confidence=70, reason="Insufficient content"
    )
    sdk = Mock()
    sdk.models.generate_content.return_value = SimpleNamespace(
        parsed=expected.model_dump(mode="json")
    )
    client = GeminiClient(
        GeminiConfig(api_key="fake-key"), client_factory=lambda **_: sdk
    )
    assert client.generate_structured(
        "public publisher", SourceAnalysis
    ) == expected
    assert sdk.models.generate_content.call_count == 1


def test_nvidia_deprecated_model_env_override_is_replaced(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "fake")
    monkeypatch.setenv("NVIDIA_FALLBACK_ENABLED", "true")
    monkeypatch.setenv("NVIDIA_FALLBACK_MODEL", "openai/gpt-oss-20b")
    monkeypatch.delenv("GROQ_FALLBACK_ENABLED", raising=False)
    (config,) = free.enabled_configs()
    assert config.name == "nvidia"
    assert config.model == "nvidia/nemotron-3.5-lightning-30b-a3b"


def test_nvidia_410_opens_model_circuit_for_24h_and_falls_back(monkeypatch):
    import openai
    from app.intelligence import free_api_fallback as module
    cfg = configured("nvidia")
    fallback = configured("groq")
    monkeypatch.setattr(module, "enabled_configs", lambda: [cfg, fallback])
    monkeypatch.setattr(module, "_ordered_configs", lambda c: c)
    nvidia_budget = module.RequestBudget(cfg)
    groq_budget = module.RequestBudget(fallback)
    monkeypatch.setattr(
        module, "_get_budget",
        lambda c: nvidia_budget if c.name == "nvidia" else groq_budget,
    )
    pauses = []
    monkeypatch.setattr(
        module, "_record_permanent_model_failure",
        lambda c, seconds: pauses.append((c.model, seconds)),
    )
    class RetiredEndpoint(Exception):
        status_code = 410

    calls = []
    def create(**kwargs):
        calls.append(kwargs["model"])
        if kwargs["model"] == cfg.model:
            raise RetiredEndpoint("Gone")
        return mock_response(37)
    monkeypatch.setattr(
        openai, "OpenAI",
        lambda **_: SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        ),
    )
    assert module.generate_structured("public tender A", Sample).value == 37
    assert module.generate_structured("public tender B", Sample).value == 37
    assert calls == [cfg.model, fallback.model, fallback.model]
    assert pauses == [(cfg.model, 86400)]


def test_shared_model_quarantine_prevents_new_process_requests(
    monkeypatch, isolated_session_factory,
):
    from app import database
    from app.intelligence import free_api_fallback as module
    monkeypatch.setenv("AI_SHARED_PROVIDER_BUDGETS", "true")
    monkeypatch.setattr(database, "SessionLocal", isolated_session_factory)
    cfg = configured("nvidia", rpm=40, tpm=50000, rpd=1000, tpd=1000000)
    fresh_cfg = configured("nvidia", model="meta/new-nvidia-model",
                           rpm=40, tpm=50000, rpd=1000, tpd=1000000)
    module._record_permanent_model_failure(cfg, 86400)
    assert not module._reserve_shared_budget(cfg, 100)
    assert module._reserve_shared_budget(fresh_cfg, 100)
