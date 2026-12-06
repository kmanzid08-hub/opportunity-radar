"""Conservative AI normalization never fabricates applicant eligibility or geography."""
import pytest
from pydantic import ValidationError

from app.intelligence.claim_normalization import normalize_opportunity_claims
from app.intelligence.schemas import OpportunityAnalysis


def candidate():
    return {
        "decision": "REVIEW",
        "confidence": 70,
        "reason": "Limited information",
        "opportunity_type": "UNKNOWN",
        "status": "UNKNOWN",
    }


@pytest.mark.parametrize("status", ["UNSPECIFIED", "UNRESTRICTED"])
def test_nonrestricted_inconsistent_applicant_types_never_become_restrictions(status):
    raw = candidate()
    raw["bidder_eligibility"] = {
        "status": status,
        "allowed_applicant_types": ["INDIVIDUAL"],
        "evidence": ["Applicants must be qualified individual consultants"] if status == "UNRESTRICTED" else [],
    }
    result = OpportunityAnalysis.model_validate(normalize_opportunity_claims(raw, "OpportunityAnalysis"))
    assert result.bidder_eligibility.allowed_applicant_types == []
    assert result.bidder_eligibility.status.value in {"UNSPECIFIED", "UNRESTRICTED"}


def test_unspecified_unsupported_evidence_is_removed():
    raw = candidate()
    raw["bidder_eligibility"] = {
        "status": "UNSPECIFIED",
        "evidence": ["unsupported assertion"],
    }
    normalized = normalize_opportunity_claims(raw, "OpportunityAnalysis")
    assert normalized["bidder_eligibility"]["evidence"] == []
    assert normalized["bidder_eligibility"]["evidence_strength"] == "AMBIGUOUS"


def test_missing_delivery_country_downgrades_scope_without_invention():
    raw = candidate()
    raw.update(geographic_scope="SINGLE_COUNTRY", delivery_countries=[], country="Rwanda")
    result = OpportunityAnalysis.model_validate(normalize_opportunity_claims(raw, "OpportunityAnalysis"))
    assert result.geographic_scope.value == "UNKNOWN"
    assert result.delivery_countries == []
    assert result.country is None


def test_explicit_country_is_never_replaced():
    raw = candidate()
    raw.update(geographic_scope="SINGLE_COUNTRY", delivery_countries=["Rwanda"])
    result = OpportunityAnalysis.model_validate(normalize_opportunity_claims(raw, "OpportunityAnalysis"))
    assert result.delivery_countries == ["Rwanda"]
    assert result.country == "Rwanda"


def test_restricted_applicant_without_evidence_still_fails_closed():
    raw = candidate()
    raw["bidder_eligibility"] = {
        "status": "RESTRICTED",
        "allowed_applicant_types": ["CONSULTING_FIRM"],
        "evidence": [],
    }
    with pytest.raises(ValidationError):
        OpportunityAnalysis.model_validate(normalize_opportunity_claims(raw, "OpportunityAnalysis"))


def test_non_opportunity_schema_is_untouched():
    raw = {"status": "UNSPECIFIED", "allowed_applicant_types": ["INDIVIDUAL"]}
    assert normalize_opportunity_claims(raw, "CompanyMatch") == raw
