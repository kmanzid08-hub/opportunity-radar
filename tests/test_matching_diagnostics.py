"""Match diagnostics distinguish low scores from hard conflicts and missing profiles."""
from app.intelligence.matching_engine import (
    CompanyMatchOutcome, CompanyMatchProcessingStatus,
    CompanyProfileInput, match_exclusion_reasons, profile_evidence_counts,
)
from app.intelligence.schemas import CompanyMatch, MatchStrength, EvidenceStatus


def outcome(score, strength=MatchStrength.MODERATE, eligibility=EvidenceStatus.UNKNOWN, qualifies=False):
    return CompanyMatchOutcome(
        company_id=1,
        status=CompanyMatchProcessingStatus.MATCHED,
        match=CompanyMatch(
            company_id=1, score=score, match_strength=strength,
            explanation="Technical fit", recommendation="Verify experience",
            applicant_eligibility=eligibility,
        ),
        qualifies_for_feed=qualifies,
    )


def test_below_threshold_explained():
    assert match_exclusion_reasons(outcome(65), 70) == ("below_threshold",)


def test_unknown_eligibility_does_not_exclude_good_fit():
    assert match_exclusion_reasons(outcome(85, qualifies=True), 70) == ("qualified",)


def test_explicit_conflict_is_preserved_even_with_high_score():
    result = outcome(92, eligibility=EvidenceStatus.CONFLICT)
    assert match_exclusion_reasons(result, 70) == ("applicant_eligibility_conflict",)


def test_not_a_match_is_distinct_from_threshold():
    result = outcome(73, strength=MatchStrength.NOT_A_MATCH)
    assert match_exclusion_reasons(result, 70) == ("not_a_match",)


def test_matching_error_has_distinct_reason():
    result = CompanyMatchOutcome(
        company_id=1, status=CompanyMatchProcessingStatus.ERROR,
        match=None, qualifies_for_feed=False,
    )
    assert match_exclusion_reasons(result, 70) == ("matching_error",)


def test_profile_evidence_counts_no_private_values():
    profile = CompanyProfileInput(
        company_id=1, minimum_score=70,
        profile={
            "services": ["audit"],
            "capabilities": ["financial reporting", "tax"],
            "areas_of_expertise": ["assurance"],
            "experience": {"track_record": ["private client project"],
                           "relevant_experience": ["public project"]},
        },
    )
    counts = profile_evidence_counts(profile)
    assert counts == {
        "services": 1, "capabilities": 2, "expertise": 1, "experience_entries": 2,
    }
    assert "private client project" not in str(counts)
