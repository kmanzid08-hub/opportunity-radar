"""NVIDIA structured extraction must return final JSON, not spend budget on reasoning."""
from types import SimpleNamespace
import json

from app.intelligence import free_api_fallback as f
from app.intelligence.schemas import OpportunityAnalysis


def test_nvidia_structured_request_disables_thinking(monkeypatch):
    args_seen = {}
    class FakeBudget:
        def reserve(self, estimated):
            return True
        def record_success(self):
            pass

    monkeypatch.setattr(f, "_get_budget", lambda config: FakeBudget())
    monkeypatch.setattr(f, "_reserve_shared_budget", lambda config, estimated: True)
    monkeypatch.setattr("app.beta_security.reserve_ai_attempt", lambda: None)

    response_body = {
        "decision": "REVIEW", "confidence": 40,
        "reason": "Insufficient notice information",
        "opportunity_type": "UNKNOWN", "status": "UNKNOWN",
    }
    class FakeClient:
        def __init__(self, **kwargs):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
        def create(self, **kwargs):
            args_seen.update(kwargs)
            return SimpleNamespace(
                choices=[SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(content=json.dumps(response_body)),
                )],
                usage=None,
            )

    monkeypatch.setattr("openai.OpenAI", FakeClient)
    config = f.ProviderConfig(
        name="nvidia", model="nvidia/nemotron-3.5-lightning-30b-a3b",
        base_url="https://integrate.api.nvidia.com/v1",
        api_key="test", rpm=32, tpm=40000, rpd=3000, tpd=3000000,
    )
    result = f._attempt(
        config, prompt="A public listing", system_instruction="Extract carefully",
        response_schema=OpportunityAnalysis, before_attempt=None,
    )
    assert result.decision.value == "REVIEW"
    assert args_seen["extra_body"] == {
        "chat_template_kwargs": {"enable_thinking": False}
    }
    assert args_seen["response_format"] == {"type": "json_object"}
