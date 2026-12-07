from bs4 import BeautifulSoup
from app.scanners.company_websites import CompanyWebsiteScanner
from app.scanners.job_in_rwanda import JobInRwandaScanner
from app.intelligence.claim_normalization import normalize_opportunity_claims
from app.intelligence.schemas import OpportunityAnalysis


def test_generic_navigation_is_not_a_notice():
    scanner = CompanyWebsiteScanner()
    soup = BeautifulSoup("<html><head><title>Tenders</title></head><body><nav><h2>Main navigation</h2></nav><main><h1>Tenders</h1><p>Request for proposals and submission deadline information for all listings on the website.</p></main></body></html>", "html.parser")
    assert scanner._build_page_opportunity(soup, "https://example.org/tenders", "Example", "Example") is None


def test_real_notice_survives_navigation_heading():
    scanner = CompanyWebsiteScanner()
    soup = BeautifulSoup("<nav><h1>Main navigation</h1></nav><main><h1>Request for proposals for independent audit</h1><p>Eligible firms are invited to submit proposals for independent financial audit services. Submission deadline 15 December 2026.</p></main>", "html.parser")
    result = scanner._build_page_opportunity(soup, "https://example.org/audit", "Example", "Example")
    assert result is not None
    assert result.title == "Request for proposals for independent audit"


def test_job_board_parser_skips_navigation_heading():
    scanner = JobInRwandaScanner()
    soup = BeautifulSoup("<nav><h1>Main navigation</h1></nav><main><h1>Independent External Audit Services</h1></main>", "html.parser")
    assert scanner._extract_detail_title(soup) == "Independent External Audit Services"
    assert not scanner._is_listing_href("/jobs/tender")
    assert scanner._is_listing_href("/job/independent-external-audit")


def test_recover_unambiguous_formats_without_inventing_claims():
    data = dict(decision="REVIEW", confidence=60, reason="Check source",
                opportunity_type="UNKNOWN", status="UNKNOWN",
                eligibility_countries="Rwanda", required_documents="Tax clearance",
                deadline="2026-12-15T17:00:00+02:00", deliverables=None)
    normalized = normalize_opportunity_claims(data, "OpportunityAnalysis")
    result = OpportunityAnalysis.model_validate(normalized)
    assert result.eligibility_countries == ["Rwanda"]
    assert result.required_documents == ["Tax clearance"]
    assert result.deadline.isoformat() == "2026-12-15"
    assert result.deliverables == []
    assert result.bidder_eligibility.allowed_applicant_types == []


def test_conflicting_decision_alias_not_silently_removed():
    data = {"decision": "REVIEW", "decision_verb": "ACCEPT"}
    assert "decision_verb" in normalize_opportunity_claims(data, "OpportunityAnalysis")


def test_short_repost_requires_unambiguous_notice_link():
    scanner = CompanyWebsiteScanner()
    for html in (
        '<main><h1>RFP for consultancy</h1><a href="https://issuer.test/">Homepage</a></main>',
        '<main><h1>Tenders</h1><a href="https://issuer.test/one">Original notice</a></main>',
        '<main><h1>RFP for consultancy</h1><a href="https://issuer.test/a">Original notice</a>'
        '<a href="https://issuer.test/b">Next</a></main>',
    ):
        soup = BeautifulSoup(html, "html.parser")
        assert scanner._build_page_opportunity(soup, "https://portal.test/", None, "Portal") is None
