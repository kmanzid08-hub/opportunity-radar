"""Prompt budget and response normalization regressions; no external calls."""
import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.intelligence import free_api_fallback as f
from app.intelligence.claim_normalization import normalize_opportunity_claims
from app.intelligence.opportunity_analyzer import OPPORTUNITY_SYSTEM_INSTRUCTION, analyze_opportunity
from app.intelligence.schemas import OpportunityAnalysis


def base_result():
    return dict(decision="REVIEW", confidence=50, reason="Incomplete evidence",
                opportunity_type="UNKNOWN", status="UNKNOWN")


def test_compact_schema_preserves_fields_constraints_and_legal_descriptions():
    old = OpportunityAnalysis.model_json_schema()
    new = f._compact_schema(OpportunityAnalysis)
    assert old["properties"].keys() == new["properties"].keys()
    assert new["required"] == old["required"]
    assert new["additionalProperties"] is False
    assert new["properties"]["confidence"]["minimum"] == 0
    assert new["properties"]["confidence"]["maximum"] == 100
    assert new["$defs"]["ApplicantType"]["enum"] == old["$defs"]["ApplicantType"]["enum"]
    assert new["$defs"]["BidderEligibility"]["properties"]["evidence"]["description"] == old["$defs"]["BidderEligibility"]["properties"]["evidence"]["description"]
    assert len(json.dumps(new, separators=(",", ":"))) < len(json.dumps(old))


def test_schema_metadata_removed_only_for_known_dialect():
    data = base_result() | {"$schema": "https://json-schema.org/draft/2020-12/schema"}
    assert OpportunityAnalysis.model_validate(normalize_opportunity_claims(data, "OpportunityAnalysis")).confidence == 50
    for field in ({"$schema": "invented"}, {"opportunity_status": "ACTIVE"}, {"bidder_eligibility": {"unexpected": True}}):
        with pytest.raises(ValidationError):
            OpportunityAnalysis.model_validate(normalize_opportunity_claims(base_result() | field, "OpportunityAnalysis"))


def test_prompt_preserves_text_and_unique_links_and_does_not_infer():
    seen = {}
    class Client:
        def generate_structured(self, prompt, schema, **kwargs):
            seen["prompt"] = prompt
            seen["system"] = kwargs["system_instruction"]
            return OpportunityAnalysis.model_validate(base_result())
    text = "Invitation to bid.\n\n\nOnly  consulting\tfirms may apply.\nDeadline: 2026-12-31."
    analyze_opportunity(source_url="https://example.org/rfp", page_content=text,
                        outgoing_links=["https://example.org/tor.pdf"]*3, client=Client())
    assert "Only consulting firms may apply." in seen["prompt"]
    assert "Deadline: 2026-12-31." in seen["prompt"]
    assert seen["prompt"].count("https://example.org/tor.pdf") == 1
    assert "never evidence" in seen["system"]
    assert "verbatim DIRECT" in seen["system"]


def test_compacted_medium_notice_fits_conservative_groq_budget():
    schema = json.dumps(f._compact_schema(OpportunityAnalysis), separators=(",", ":"))
    # Representative 6,000-character public notice plus metadata.
    prompt = "Public notice. " + "x" * 6000
    estimate = f._reserve_usage(prompt, OPPORTUNITY_SYSTEM_INSTRUCTION, schema, 2000)
    assert estimate <= 7000
    print("Representative estimated Groq tokens:", estimate)


def test_public_fallback_not_repeated_immediately(monkeypatch):
    from app.intelligence import openai_fallback
    from app.intelligence.gemini_client import GeminiAPIError, GeminiClient, GeminiConfig
    from app.intelligence.gemini_diagnostics import GeminiDiagnostic
    calls = []
    monkeypatch.setattr(f, "any_enabled", lambda: True)
    def community(*args, **kwargs):
        calls.append("community")
        raise f.FreeAPIError("quota")
    monkeypatch.setattr(f, "generate_structured", community)
    client = GeminiClient(GeminiConfig(api_key="test"), max_attempts=1)
    def unavailable(*args, **kwargs):
        raise GeminiAPIError("unavailable", diagnostic=GeminiDiagnostic("MODEL_UNAVAILABLE", 503, True))
    monkeypatch.setattr(client, "_generate", unavailable)
    monkeypatch.setattr(openai_fallback, "fallback_enabled", lambda: True)
    monkeypatch.setattr(openai_fallback, "generate_structured", lambda *args, **kwargs: OpportunityAnalysis.model_validate(base_result()))
    assert client.generate_structured("public notice", OpportunityAnalysis).confidence == 50
    assert calls == ["community"]
