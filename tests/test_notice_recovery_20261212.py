"""Regression coverage for disputed audit tenders and bounded extraction."""
from datetime import date
from types import SimpleNamespace

import pytest

from app.intelligence import free_api_fallback as fallback
from app.intelligence.applicant_evidence import direct_applicant_types
from app.intelligence.claim_normalization import normalize_opportunity_claims
from app.intelligence.gemini_client import GeminiResponseError
from app.intelligence.notice_evidence import explicit_submission_date, firm_notice_conflict, guard_analysis
from app.intelligence import notice_sections
from app.intelligence.schemas import OpportunityAnalysis
from app.intelligence.opportunity_pipeline import OpportunityProcessingStatus
from app import quality_recovery as recovery
from app.schemas import RawOpportunity

TODAY = date(2026, 12, 12)
ARCT = "Eligible and interested audit firms are invited to submit separate Technical and Financial Proposals in accordance with the requirements outlined in Section 8 of these Terms of Reference."
COFFEE = "Question Coffee Ltd (QC) and Sustainable Coffee Rwanda Ltd (SCR) invite qualified, registered and independent audit firms to submit proposals for the external audit of each Entity for the financial year ended 31 December 2026."
NOTICE = ARCT + " Clarification deadline: 10 December 2026. Deadline for submission of proposals is 15th December 2026. Final report due 28 February 2027."


def negative():
    return OpportunityAnalysis(decision="REJECT", confidence=95, reason="Recruitment",
        title="External audit firm", opportunity_type="JOB_VACANCY", status="ACTIVE")


@pytest.mark.parametrize("clause", [ARCT, COFFEE])
def test_explicit_audit_firm_invitation(clause):
    assert direct_applicant_types([clause]) == {"CONSULTING_FIRM"}
    text = clause + " Submission deadline: 15 December 2026."
    assert firm_notice_conflict("RFP for external audit services", text, TODAY)
    result = guard_analysis(negative(), "RFP for external audit services", text, TODAY)
    assert result.decision.value == "REVIEW"
    assert result.deadline == date(2026, 12, 15)


def test_literal_deadline_not_report_or_clarification_date():
    assert explicit_submission_date(NOTICE) == date(2026, 12, 15)
    assert explicit_submission_date("Deadline for submission: 15 December 2026. Bid deadline: 17 December 2026.") is None
    assert explicit_submission_date("Submission deadline: 03/04/2026.") is None


def test_negation_and_vacancies_not_reinstated():
    assert not direct_applicant_types(["Audit firms are not invited to submit proposals."])
    assert direct_applicant_types(["Only individual consultants may apply."]) == {"INDIVIDUAL"}
    result = guard_analysis(negative(), "Recruitment of accountant", "Individuals may apply. Application deadline: 15 December 2026.", TODAY)
    assert result.decision.value == "REJECT"
    assert guard_analysis(negative(), "Audit RFP", NOTICE + " The tender has been cancelled.", TODAY).status.value == "CLOSED"
    assert guard_analysis(negative(), "Audit RFP", NOTICE, date(2026, 12, 16)).status.value == "EXPIRED"


def test_invalid_delivery_labels_do_not_create_country():
    raw = {"decision": "REVIEW", "confidence": 80, "reason": "Unknown delivery",
           "opportunity_type": "UNKNOWN", "status": "UNKNOWN",
           "geographic_scope": "SINGLE_COUNTRY", "delivery_countries": ["Kigali"], "country": "Rwanda"}
    result = OpportunityAnalysis.model_validate(normalize_opportunity_claims(raw, "OpportunityAnalysis"))
    assert result.geographic_scope.value == "UNKNOWN"
    assert result.delivery_countries == [] and result.country is None


def test_section_coverage_and_resume(monkeypatch):
    monkeypatch.setattr(notice_sections, "enabled", lambda: True)
    source = "Opening " + "A " * 2900 + "middle " + "B " * 2900 + "closing"
    chunks = notice_sections.sections(source)
    assert chunks[0].startswith("Opening") and chunks[-1].endswith("closing")
    assert len(chunks) >= 3
    assert all(a[-notice_sections.OVERLAP:] == b[:notice_sections.OVERLAP] for a,b in zip(chunks,chunks[1:]))
    cache, calls = {}, []
    def generate(prompt, schema, **kw):
        chunk = prompt.split("\n", 1)[1].rsplit("\n", 1)[0]
        calls.append(chunk)
        return schema(quotes=[" ".join(chunk.split())[:80].strip()])
    client = SimpleNamespace(generate_structured=generate)
    with pytest.raises(GeminiResponseError, match="incomplete"):
        notice_sections.section_packet(source, client, max_new=1, read=cache.get, write=cache.__setitem__)
    assert len(cache) == len(calls) == 1
    packet = notice_sections.section_packet(source, client, max_new=10, read=cache.get, write=cache.__setitem__)
    assert packet.startswith("Opening") and len(calls) == len(chunks)
    with pytest.raises(ValueError):
        notice_sections.validated_quotes("actual notice", ["invented notice"])


def test_quota_pause_only_for_minute_window():
    cfg = fallback.ProviderConfig(name="nvidia", model="test", base_url="https://example.org",
                                  api_key="test", rpm=1, tpm=1000, rpd=4, tpd=3000)
    budget = fallback.RequestBudget(cfg, clock=lambda: 100.0)
    fallback.reset_minute_deferral()
    assert budget.reserve(500)
    assert not budget.reserve(400)
    assert fallback.minute_deferral_seen()
    fallback.reset_minute_deferral()
    assert not budget.reserve(1001)
    assert not fallback.minute_deferral_seen()


@pytest.mark.parametrize("status", [OpportunityProcessingStatus.VERIFIED, OpportunityProcessingStatus.REVIEW])
def test_recovery_uses_fresh_notice_and_requires_verified(monkeypatch, status):
    old = RawOpportunity(None, "External audit RFP", "example.org", "https://example.org/a", "old text")
    fresh = RawOpportunity(None, "External audit RFP", "example.org", old.source_url, NOTICE)
    marks, saved = [], []
    monkeypatch.setattr(recovery, "pending_recovery", lambda limit: [("a", old)])
    monkeypatch.setattr(recovery, "fresh_notice", lambda old, fetcher: fresh)
    monkeypatch.setattr(recovery.q, "record_checkpoint", marks.append)
    monkeypatch.setattr(recovery.q, "now", lambda: __import__("datetime").datetime(2026, 12, 12, tzinfo=__import__("datetime").timezone.utc))
    def analyze(raw, **kw):
        assert raw is fresh and raw.deadline == date(2026, 12, 15)
        assert kw["force_reanalysis"] and kw["require_verified"]
        return SimpleNamespace(status=status, analysis=SimpleNamespace(deadline=raw.deadline))
    counts = recovery.run_quality_recovery(fetcher=object(), analyze=analyze,
        save=lambda raw, result: saved.append(raw) or "new")
    if status is OpportunityProcessingStatus.VERIFIED:
        assert counts == (1, 0) and saved == [fresh]
        assert "quality-recovered:a" in marks
    else:
        assert counts == (0, 1) and not saved
        assert "quality-recovered:a" not in marks
