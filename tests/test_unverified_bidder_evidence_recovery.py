"""Unverifiable bidder eligibility must never make a notice silently disappear."""
from datetime import date

from app.intelligence.opportunity_analyzer import analyze_opportunity
from app.intelligence.schemas import OpportunityAnalysis


class StubGemini:
    def __init__(self, result):
        self.result = result

    def generate_structured(self, *args, **kwargs):
        return self.result


def test_unsupported_bidder_quote_is_downgraded_to_unspecified(monkeypatch):
    from app.intelligence import openai_fallback
    monkeypatch.setattr(openai_fallback, "fallback_enabled", lambda: False)
    result = OpportunityAnalysis(
        decision="REVIEW",
        confidence=45,
        reason="Notice is incomplete",
        opportunity_type="UNKNOWN",
        status="UNKNOWN",
    )
    # A provider may emit a quote not actually found on the page.
    result.bidder_eligibility.evidence = ["fabricated applicant permission"]
    classified = analyze_opportunity(
        source_url="https://example.org/notice",
        page_content="Public invitation with insufficient eligibility information.",
        client=StubGemini(result),
        as_of_date=date(2026, 12, 6),
    )
    assert classified.bidder_eligibility.status.value == "UNSPECIFIED"
    assert classified.bidder_eligibility.allowed_applicant_types == []
    assert classified.bidder_eligibility.evidence == []
